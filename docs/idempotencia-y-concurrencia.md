# Idempotencia y concurrencia

Hay tres cosas que un ledger no puede permitir:

1. Que dos requests simultáneos gasten el mismo saldo (doble gasto).
2. Que un reintento ejecute la misma operación dos veces.
3. Que dos operaciones se bloqueen entre sí para siempre (deadlock).

Cada una se resuelve con un mecanismo distinto. Este documento explica los tres y cómo encajan.

## 1. Doble gasto: bloqueo pesimista

Si dos transferencias leen el saldo al mismo tiempo, las dos ven 1000 y las dos descuentan 800. La solución es que la segunda no pueda leer el saldo hasta que la primera termine:

```sql
SELECT ... FROM accounts JOIN account_balances ... WHERE id = :id FOR UPDATE
```

`FOR UPDATE` toma un lock sobre la fila. Cualquier otra transacción que quiera bloquear la misma fila espera hasta el `COMMIT` o el `ROLLBACK` de la primera. Cuando por fin la lee, ve el saldo ya actualizado.

```mermaid
sequenceDiagram
    participant T1 as Transferencia 1
    participant PG as PostgreSQL
    participant T2 as Transferencia 2

    T1->>PG: SELECT saldo FOR UPDATE
    PG-->>T1: 1000
    T2->>PG: SELECT saldo FOR UPDATE
    Note over T2,PG: espera...
    T1->>PG: saldo = 200, COMMIT
    PG-->>T2: 200
    T2->>T2: 200 no alcanza para 800, responde 422
```

Elegí bloqueo pesimista y no optimista (comparar una versión y reintentar si cambió) porque en una billetera la contención sobre una misma cuenta es justamente el caso que importa. Con locking optimista, 50 requests sobre la misma cuenta generarían una lluvia de reintentos; con pesimista simplemente hacen fila.

## 2. Deadlocks: siempre el mismo orden

El bloqueo trae un problema nuevo. Si A le transfiere a B mientras B le transfiere a A:

```text
T1 bloquea A, quiere B          T2 bloquea B, quiere A
          └──── esperan para siempre ────┘
```

Postgres lo detecta y mata a una de las dos, pero eso es un error para el cliente. La solución es que todas las operaciones bloqueen las cuentas en el mismo orden global, de menor a mayor `id`:

```text
T1 (A→B): bloquea min(A,B), después max(A,B)
T2 (B→A): bloquea min(A,B), después max(A,B)
```

Ahora la segunda espera en la primera cuenta, sin tener nada bloqueado, y el ciclo no se puede formar.

Las cuentas se bloquean **de a una**, con una consulta por cuenta. Un solo `SELECT ... WHERE id IN (...) ORDER BY id FOR UPDATE` parecería equivalente, pero el orden en que Postgres toma los locks depende del plan de ejecución, no del `ORDER BY`. De a una, el orden es el que decide el código.

Esto vale para las tres operaciones: la transferencia ordena origen y destino, el depósito ordena la wallet y la settlement, y la reversa ordena todas las cuentas de los asientos originales.

## 3. Reintentos: idempotencia en dos capas

El cliente manda una `Idempotency-Key` (por ejemplo un UUID) con cada operación. Si la red se corta y reintenta con la misma clave, la operación no se repite: recibe la respuesta original.

### Capa 1: Redis (rápida y opcional)

```text
SET idem:<clave> <token> NX PX 30000
```

- **Si la obtiene**, este request es el primero y sigue.
- **Si no**, ya hay otro request con esa clave en curso. En lugar de ir a la base y quedarse bloqueado ocupando una conexión, consulta cada 50 ms si el original ya terminó. Cada consulta abre y cierra una conexión, así que no la retiene.
  - Cuando el original termina, devuelve la respuesta guardada.
  - Si el lock de Redis se libera sin que haya una respuesta (el original falló de forma inesperada), toma el lock y ejecuta.
  - Si pasan 10 segundos, responde `409 idempotency_request_in_progress`.

El lock se libera con un script Lua que borra la clave **solo si el token sigue siendo el suyo**. Así, si el lock venció por TTL y otro request lo tomó, no se lo borra.

¿Por qué hace falta esta capa? El pool tiene 10 conexiones. Sin Redis, 10 reintentos simultáneos de la misma operación ocuparían las 10 esperando en el índice único, y cualquier otro request quedaría sin conexión.

### Capa 2: Postgres (la que garantiza)

```sql
BEGIN;
INSERT INTO idempotency_keys (key, endpoint, request_hash, status)
VALUES (:key, :endpoint, :hash, 'IN_PROGRESS')
ON CONFLICT (key) DO NOTHING
RETURNING key;
-- ...caso de uso...
UPDATE idempotency_keys SET status = 'COMPLETED', response_code = ..., response_body = ...;
COMMIT;
```

Lo importante es que el registro de la clave y los asientos están **en la misma transacción**. No hay forma de que quede uno sin el otro:

- Si el caso de uso falla de forma inesperada, se revierte todo, la clave incluida, y el reintento ejecuta desde cero.
- Si el `COMMIT` sale bien, la clave y los asientos quedan juntos.

Si dos requests con la misma clave llegan a la base al mismo tiempo (por ejemplo, porque Redis no está), el segundo `INSERT` queda bloqueado en el índice único hasta que el primero confirme. Ahí el `ON CONFLICT DO NOTHING` no inserta nada, el request lee la fila ya completada y devuelve esa respuesta.

### Los errores de negocio también se guardan

El caso de uso corre adentro de un savepoint:

```python
try:
    async with session.begin_nested():
        status_code, body = await handler(session)
except DomainError as exc:
    status_code, body = exc.status_code, exc.to_body()
# se guarda status_code y body, sea éxito o error
```

Si falla por saldo insuficiente, se revierte solo el savepoint (sin asientos ni transacción) y se guarda el `422`. Un reintento recibe exactamente ese `422`.

Sin esto, un cliente podría reintentar una transferencia rechazada hasta que justo entre un depósito, y la operación "rechazada" terminaría ejecutándose minutos después.

### Clave reusada con otro contenido

El hash es el SHA-256 del endpoint más el payload serializado con las claves ordenadas, así que `{"a":1,"b":2}` y `{"b":2,"a":1}` dan el mismo hash. Si llega una clave conocida con otro hash, la respuesta es `409 idempotency_key_reused`. Eso evita que un bug del cliente que reusa claves termine devolviendo la respuesta de otra operación.

### Estados de una clave

```mermaid
stateDiagram-v2
    [*] --> EnVuelo: SET NX en Redis
    EnVuelo --> IN_PROGRESS: INSERT en Postgres
    IN_PROGRESS --> COMPLETED: COMMIT (éxito o error de negocio)
    IN_PROGRESS --> [*]: ROLLBACK (error inesperado, la fila desaparece)
    COMPLETED --> COMPLETED: reintento con el mismo hash → misma respuesta
    COMPLETED --> Conflicto: reintento con otro hash → 409
```

`IN_PROGRESS` solo se ve adentro de la transacción que la creó. Para cualquier otra transacción, la clave no existe o está `COMPLETED`.

## Cómo encaja todo

```mermaid
flowchart TD
    A[Request con Idempotency-Key] --> B{SET NX en Redis}
    B -->|lo obtuvo| D[BEGIN + INSERT clave]
    B -->|ya existe| W[Esperar sin ocupar conexión]
    B -->|Redis caído| D
    W -->|el original terminó| RP[Devolver respuesta guardada]
    W -->|el lock se liberó sin respuesta| D
    W -->|10 s| E409[409 en curso]
    D -->|insertada| L[Bloquear cuentas en orden de id]
    D -->|ya existía| H{¿Mismo hash?}
    H -->|sí| RP
    H -->|no| K409[409 clave reusada]
    L --> V{¿Reglas OK?}
    V -->|sí| P[Asientos + saldos]
    V -->|no| S[Rollback del savepoint]
    P --> G[Guardar respuesta + COMMIT]
    S --> G
    G --> T{Trigger: ¿balancea?}
    T -->|sí| OK[Respuesta al cliente]
    T -->|no| X[COMMIT falla, no queda nada]
```

## Qué pasa en cada caso de carrera

| Escenario | Qué lo resuelve | Resultado |
|---|---|---|
| 50 transferencias simultáneas desde una cuenta con saldo para 10 | `FOR UPDATE` | 10 pasan, 40 reciben `422` |
| 10 reintentos simultáneos con la misma clave | Redis + índice único | Se ejecuta una vez, 10 respuestas iguales |
| A→B y B→A a la vez | Orden de bloqueo por id | Las dos pasan, sin deadlock |
| 10 reversas simultáneas de la misma transacción | `FOR UPDATE` sobre la original + índice parcial | Una pasa, las otras reciben `409` |
| Dos depósitos crean la settlement a la vez | `ON CONFLICT DO NOTHING` + id determinista | Se crea una sola |
| Redis caído durante todo lo anterior | Postgres | Mismos resultados |

Cada fila de esta tabla tiene un test (ver [testing.md](testing.md)).

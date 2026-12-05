# Flujos

Diagramas de secuencia de las tres operaciones que mueven plata. Las tres pasan por el mismo envoltorio de idempotencia, que está detallado en [idempotencia-y-concurrencia.md](idempotencia-y-concurrencia.md). Para no repetirlo en cada diagrama, acá aparece resumido.

## Transferencia

`POST /v1/transfers`, el caso feliz.

```mermaid
sequenceDiagram
    autonumber
    participant C as Cliente
    participant API as FastAPI
    participant R as Redis
    participant PG as PostgreSQL

    C->>API: POST /v1/transfers + Idempotency-Key
    API->>API: valida API key, header y payload
    API->>R: SET idem:KEY NX PX 30000
    R-->>API: OK (somos el primero)
    API->>PG: BEGIN
    API->>PG: INSERT idempotency_keys ON CONFLICT DO NOTHING
    PG-->>API: insertada
    API->>PG: SAVEPOINT
    Note over API,PG: ids ordenados de menor a mayor
    API->>PG: SELECT cuenta + saldo (id menor) FOR UPDATE
    API->>PG: SELECT cuenta + saldo (id mayor) FOR UPDATE
    API->>API: valida estado, moneda y saldo
    API->>PG: INSERT transactions
    API->>PG: UPDATE account_balances (origen y destino)
    API->>PG: INSERT ledger_entries (DEBIT + CREDIT)
    API->>PG: RELEASE SAVEPOINT
    API->>PG: UPDATE idempotency_keys SET COMPLETED, respuesta
    API->>PG: COMMIT
    Note over PG: trigger diferido verifica créditos - débitos = 0
    API->>R: DEL idem:KEY (solo si sigue siendo nuestro)
    API-->>C: 201 + Idempotent-Replayed: false
```

### Si no hay saldo

El caso de uso lanza `InsufficientFunds` adentro del savepoint. Se revierte solo el savepoint, así que no queda ni la transacción ni los asientos, pero la fila de idempotencia sigue en pie y se completa con el error:

```mermaid
sequenceDiagram
    participant API as FastAPI
    participant PG as PostgreSQL

    API->>PG: SAVEPOINT
    API->>PG: SELECT ... FOR UPDATE (cuentas)
    API->>API: saldo 100, se piden 500
    API->>PG: ROLLBACK TO SAVEPOINT
    API->>PG: UPDATE idempotency_keys SET COMPLETED, 422 + cuerpo del error
    API->>PG: COMMIT
```

Si el cliente reintenta con la misma clave, recibe el mismo `422`, aunque mientras tanto la cuenta haya recibido fondos. Para intentar de nuevo después de cargar saldo, tiene que mandar una clave nueva. Es lo esperable: una clave identifica un intento, y ese intento ya tuvo su respuesta.

## Depósito

`POST /v1/deposits`. Es igual a una transferencia, salvo que la contrapartida es la cuenta de settlement de la moneda.

```mermaid
sequenceDiagram
    autonumber
    participant API as FastAPI
    participant PG as PostgreSQL

    Note over API,PG: ya dentro de la transacción y del savepoint
    API->>API: settlement_id = uuid5(moneda)
    API->>PG: INSERT accounts (settlement) ON CONFLICT DO NOTHING
    API->>PG: INSERT account_balances (settlement) ON CONFLICT DO NOTHING
    API->>PG: SELECT ... FOR UPDATE de wallet y settlement, en orden de id
    API->>API: wallet es USER_WALLET, ACTIVE y de la misma moneda
    API->>PG: INSERT transactions (DEPOSIT)
    API->>PG: UPDATE saldos (settlement baja, wallet sube)
    API->>PG: INSERT ledger_entries (DEBIT settlement, CREDIT wallet)
```

La settlement no pasa por el chequeo de saldo negativo porque no es una `USER_WALLET`. Su saldo negativo es justamente el registro de cuánta plata entró.

## Reversa

`POST /v1/transactions/{id}/reversals`. Genera una transacción nueva con los asientos invertidos. La original no se toca.

```mermaid
sequenceDiagram
    autonumber
    participant API as FastAPI
    participant PG as PostgreSQL

    Note over API,PG: ya dentro de la transacción y del savepoint
    API->>PG: SELECT transacción original FOR UPDATE
    alt no existe
        API-->>API: 404
    else es una reversa o no está COMPLETED
        API-->>API: 422 invalid_reversal
    end
    API->>PG: ¿ya hay una reversa con este padre?
    alt ya existe
        API-->>API: 409 already_reversed
    end
    API->>PG: SELECT asientos de la original
    API->>PG: SELECT ... FOR UPDATE de las cuentas involucradas, en orden
    API->>API: ninguna cuenta CLOSED
    API->>API: el destino original tiene saldo para devolver
    API->>PG: INSERT transactions (REVERSAL, parent = original)
    API->>PG: UPDATE saldos
    API->>PG: INSERT ledger_entries invertidos
```

Algunos detalles:

- **Bloquear la transacción original** es lo que serializa dos reversas simultáneas de la misma operación. La segunda espera, y cuando entra ya ve la reversa de la primera y responde `409`.
- **El índice único parcial** es la red de seguridad. Si por algún motivo dos reversas llegaran a insertar a la vez, una fallaría en la base.
- **Cuentas congeladas**: se pueden revertir transacciones que involucran una cuenta `FROZEN`. Tiene sentido: congelar una cuenta no debería impedir devolverle plata a otra persona. Las `CLOSED` sí bloquean la reversa.
- **Saldo insuficiente**: si Bob recibió 1500 y ya gastó 1000, revertir esa transferencia dejaría su cuenta en -500. Se rechaza con `422 insufficient_funds`, con el mismo chequeo que una transferencia normal.

## Consulta del historial

`GET /v1/accounts/{id}/ledger?limit=50&cursor=...`

```mermaid
sequenceDiagram
    participant C as Cliente
    participant API as FastAPI
    participant PG as PostgreSQL

    C->>API: GET /ledger?limit=50
    API->>PG: SELECT ... WHERE account_id = X ORDER BY id DESC LIMIT 51
    PG-->>API: 51 filas
    API-->>C: 50 items + next_cursor = id del último
    C->>API: GET /ledger?limit=50&cursor=ID
    API->>PG: SELECT ... WHERE account_id = X AND id < ID ORDER BY id DESC LIMIT 51
    PG-->>API: 12 filas
    API-->>C: 12 items + next_cursor = null
```

Se pide una fila de más para saber si hay otra página sin tener que hacer un `COUNT`. La paginación por cursor (keyset) no se degrada con el tamaño del historial, a diferencia de `OFFSET`, y no saltea ni repite filas si entran asientos nuevos mientras se pagina.

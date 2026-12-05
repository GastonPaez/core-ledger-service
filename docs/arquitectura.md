# Arquitectura de la aplicación

Es un servicio FastAPI bastante chico. La complejidad no está en la cantidad de código sino en el orden en que pasan las cosas dentro de una transacción.

## Vista general

```mermaid
flowchart LR
    C[Cliente] -->|HTTPS| MW[Middleware<br/>rate limit]
    MW --> DEP[Dependencias<br/>API key + Idempotency-Key]
    DEP --> R[Router /v1]
    R --> IDEM[idempotency.py]
    IDEM -->|SET NX| REDIS[(Redis)]
    IDEM --> SVC[services/ledger.py]
    SVC --> PG[(PostgreSQL)]
    IDEM --> PG
    MW -.->|INCR| REDIS
```

Postgres es la única fuente de verdad. Redis acelera y protege, pero si desaparece el sistema sigue dando resultados correctos.

## Capas

```text
app/
├── main.py              Arma la app: routers, middleware de rate limit, manejo de errores
├── config.py            Settings leídos de variables de entorno
├── db.py                Engine async, sesiones y normalización de URLs de Postgres
├── models.py            Modelos SQLAlchemy y enums
├── schemas.py           Requests y responses (Pydantic), validación de montos y monedas
├── errors.py            Errores de dominio, cada uno con su código HTTP
├── idempotency.py       Ejecución idempotente (Redis + Postgres)
├── redis_client.py      Cliente Redis y lock "en vuelo"
├── rate_limit.py        Ventana fija por cliente
├── api/
│   ├── deps.py          API key, Idempotency-Key, IP del cliente
│   ├── v1.py            Endpoints de negocio
│   └── health.py        /health y /health/ready
└── services/
    └── ledger.py        Casos de uso: cuentas, depósitos, transferencias, reversas
```

Las reglas de dependencia son simples:

- `api/` conoce a `idempotency.py` y a `services/`, pero no escribe SQL.
- `services/ledger.py` no sabe nada de HTTP. Recibe una sesión ya dentro de una transacción y lanza errores de dominio.
- `idempotency.py` no sabe nada del negocio. Recibe un `handler` y lo corre adentro de la transacción donde guarda la clave.

Esa separación es lo que permite que la clave de idempotencia y los asientos contables se confirmen en el mismo `COMMIT`.

## Recorrido de un request que mueve plata

Tomando como ejemplo `POST /v1/transfers`:

1. **Middleware de rate limit** (`main.py`). Solo aplica a rutas `/v1/`. Hace `INCR` en Redis con una ventana de un minuto por IP. Si Redis no responde, deja pasar.
2. **Dependencias** (`api/deps.py`). Si hay `API_KEY` configurada, compara el header `X-API-Key` en tiempo constante. Después exige una `Idempotency-Key` de 1 a 255 caracteres.
3. **Validación** (`schemas.py`). Pydantic rechaza montos que llegan como `float`, campos de más, monedas que no están soportadas y transferencias de una cuenta a sí misma. Los montos se redondean a 4 decimales.
4. **Idempotencia** (`idempotency.py`). Se toma el lock en Redis, se abre la transacción, se inserta la clave y se corre el caso de uso adentro de un savepoint. Está explicado en detalle en [idempotencia-y-concurrencia.md](idempotencia-y-concurrencia.md).
5. **Caso de uso** (`services/ledger.py`). Bloquea las cuentas en orden, valida, inserta la transacción y los asientos, y actualiza los saldos.
6. **Respuesta**. Se devuelve el cuerpo guardado con el header `Idempotent-Replayed`.

Los endpoints de lectura (`GET /v1/accounts/...`) se saltean los pasos 2 (la parte de idempotencia) y 4.

## Manejo de errores

Todos los errores de negocio heredan de `DomainError` y saben su código HTTP. Un único handler los convierte a JSON:

```json
{"error": {"code": "insufficient_funds", "message": "Saldo insuficiente en la cuenta ...", "details": {...}}}
```

Los errores de validación de FastAPI se reformatean a esa misma forma, con `code: "validation_error"`. Así el cliente tiene una sola estructura de error para parsear.

## Conexiones a la base

- Pool chico: 5 conexiones más 5 de overflow por instancia. En Cloud Run hay una sola instancia y Neon tiene sus propios límites.
- `pool_pre_ping` y `pool_recycle=300`, porque Neon cierra conexiones inactivas cuando suspende el cómputo.
- `db.py` acepta la URL tal como la da Neon y la adapta: cambia el driver a `asyncpg`, traduce `sslmode` y, si el host tiene `-pooler`, apaga la caché de prepared statements, que no funciona detrás de PgBouncer en modo transacción.

## Qué pasa si Redis no está

| Pieza | Con Redis | Sin Redis |
|---|---|---|
| Rate limit | Ventana fija por IP | Desactivado |
| Reintentos simultáneos | Esperan sin ocupar conexión a la base | Esperan en Postgres, bloqueados en el índice único de la clave |
| Resultado final | Correcto | Correcto |
| `/health/ready` | `"redis": "ok"` | `"redis": "disabled"` o `"degraded"` |

La CI corre toda la suite en los dos modos.

## Limitaciones conocidas

- **El rate limit usa la primera IP de `X-Forwarded-For`.** Ese valor lo puede mandar el cliente, así que alguien que quiera saltear el límite puede falsificarlo. En Cloud Run, la IP confiable es la que agrega el balanceador de Google al final de la lista. Para una demo alcanza, pero en producción habría que tomar la última IP o poner un balanceador con Cloud Armor adelante.
- **Una sola cuenta de settlement por moneda.** Todos los depósitos en ARS bloquean la misma fila. Con mucho volumen eso se vuelve un cuello de botella (ver [decisiones.md](decisiones.md)).
- **`held_amount` existe pero no se usa todavía.** Está pensado para retenciones o autorizaciones en dos pasos.

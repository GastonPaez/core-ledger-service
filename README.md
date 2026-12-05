# Core Ledger & Wallet Service

[![CI](https://github.com/GastonPaez/core-ledger-service/actions/workflows/ci.yml/badge.svg)](https://github.com/GastonPaez/core-ledger-service/actions/workflows/ci.yml)

Backend de billeteras digitales armado sobre un ledger de partida doble. Lo hice para resolver bien las partes difíciles de mover plata entre cuentas: que dos requests simultáneos no generen doble gasto, que un reintento no duplique una transferencia y que cada peso se pueda rastrear hasta su asiento.

## El problema

La forma ingenua de manejar saldos es un `UPDATE accounts SET balance = balance - 100`. Funciona hasta que:

- Dos transferencias leen el mismo saldo al mismo tiempo y las dos pasan. La cuenta queda en negativo.
- Se corta la red, el cliente reintenta y la transferencia se ejecuta dos veces.
- Aparece una diferencia y no hay forma de saber de dónde salió, porque el saldo se pisó.

Acá los movimientos se registran en un ledger que nunca se modifica, las cuentas se bloquean siempre en el mismo orden, cada operación que mueve plata exige una `Idempotency-Key` y los montos son `Decimal`, nunca `float`.

## Stack

- Python 3.12 + FastAPI, con Pydantic v2 para validar.
- PostgreSQL como fuente de verdad (transacciones, `SELECT ... FOR UPDATE`, triggers).
- Redis para rate limiting y para frenar reintentos que llegan mientras el original todavía corre. Es opcional.
- SQLAlchemy 2.0 async + Alembic.
- Pytest con tests de concurrencia reales, Ruff y mypy en modo strict.
- Docker Compose para desarrollo, GitHub Actions para CI/CD y Google Cloud Run para producción.

## Cómo se procesa una transferencia

```text
Cliente ──(POST /v1/transfers + Idempotency-Key)──▶ API
                                                     │
                     0. Redis SET NX: ¿ya hay un request con esta clave en curso?
                        si lo hay, espera y devuelve la respuesta guardada
                                                     │
                     1. Abre la transacción
                        INSERT en idempotency_keys ON CONFLICT DO NOTHING
                        (se compara el SHA-256 del payload; si cambió → 409)
                                                     │
                     2. Ordena los account_id y los bloquea con FOR UPDATE
                                                     │
                     3. Valida: cuentas activas, misma moneda, saldo suficiente
                                                     │
                     4. Inserta la transacción y sus dos asientos (DEBIT / CREDIT),
                        actualiza saldos y guarda la respuesta para la clave
                                                     │
                     5. COMMIT. Un trigger diferido verifica que créditos − débitos = 0
```

## Decisiones de diseño

**Ledger inmutable con saldos materializados.** Cada operación genera asientos en `ledger_entries` y un trigger rechaza cualquier `UPDATE` o `DELETE` sobre esa tabla. Para no tener que sumar todo el historial en cada consulta, `account_balances` se actualiza en la misma transacción. Los tests comprueban que el saldo de cada cuenta coincida con la suma de sus asientos.

**Bloqueos en orden fijo.** Si A le transfiere a B mientras B le transfiere a A, y cada request bloquea primero su cuenta de origen, se trancan entre sí. Para evitarlo, los ids se ordenan y se bloquean de a uno, siempre del menor al mayor.

**Postgres decide, Redis ayuda.** La clave de idempotencia se inserta en la misma transacción que los asientos, así que se confirman juntos o no se confirma ninguno. Redis solo evita que diez reintentos simultáneos ocupen diez conexiones a la base. Si Redis se cae, la API sigue siendo correcta: la CI corre todos los tests con Redis y sin Redis.

**Nada de float.** La API rechaza montos que llegan como número JSON con decimales. Hay que mandarlos como string (`"1500.50"`). Se guardan como `NUMERIC(20, 4)` y se opera con `Decimal`. La moneda siempre es explícita (ISO 4217).

**Las reversas no borran nada.** Revertir crea una transacción nueva, vinculada a la original por `parent_transaction_id`, con los asientos invertidos. Un índice único parcial impide revertir dos veces la misma transacción.

**Los errores también se guardan.** Si una transferencia falla por saldo insuficiente, ese `422` queda asociado a la clave. Un reintento recibe la misma respuesta aunque mientras tanto la cuenta haya recibido fondos.

## Modelo de datos

- `accounts`: titular (`owner_id`), moneda, tipo (`USER_WALLET`, `SETTLEMENT`, `SYSTEM_FEE`) y estado (`ACTIVE`, `FROZEN`, `CLOSED`).
- `account_balances`: saldo disponible, saldo retenido y versión.
- `transactions`: la operación lógica (`DEPOSIT`, `TRANSFER`, `REVERSAL`) y, si es una reversa, la transacción original.
- `ledger_entries`: los asientos. Para cada transacción, créditos − débitos = 0, y lo controla un constraint trigger que corre en el `COMMIT`.
- `idempotency_keys`: la clave, el endpoint, el hash del request, el estado y la respuesta guardada.

Los depósitos se registran contra una cuenta `SETTLEMENT` por moneda, que representa la plata que entra desde afuera. Por eso esa cuenta puede quedar en negativo.

## Endpoints

| Método | Ruta | Qué hace | Idempotency-Key |
| :--- | :--- | :--- | :---: |
| `POST` | `/v1/accounts` | Crea una billetera en una moneda | No |
| `GET` | `/v1/accounts/{account_id}` | Estado y saldo de la cuenta | No |
| `POST` | `/v1/deposits` | Acredita fondos externos | Sí |
| `POST` | `/v1/transfers` | Transfiere entre dos cuentas de la misma moneda | Sí |
| `POST` | `/v1/transactions/{id}/reversals` | Revierte una transacción | Sí |
| `GET` | `/v1/accounts/{account_id}/ledger` | Historial paginado (`?limit=&cursor=`) | No |
| `GET` | `/health`, `/health/ready` | Liveness y readiness | No |

Notas:

- Las respuestas idempotentes traen el header `Idempotent-Replayed: true|false`.
- Si está definida `API_KEY`, los endpoints de `/v1` piden el header `X-API-Key`.
- Los errores siempre tienen la misma forma: `{"error": {"code": "insufficient_funds", "message": "...", "details": {...}}}`.

| Código | Cuándo |
| :---: | :--- |
| `400` | Falta la `Idempotency-Key` |
| `404` | La cuenta o la transacción no existe |
| `409` | Clave reusada con otro payload, request todavía en curso o transacción ya revertida |
| `422` | Datos inválidos o regla de negocio (saldo, moneda, cuenta inactiva) |
| `429` | Rate limit (viene con `Retry-After`) |

Ejemplo:

```bash
curl -X POST http://localhost:8000/v1/transfers \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: 550e8400-e29b-41d4-a716-446655440000" \
  -d '{
    "source_account_id": "11111111-1111-1111-1111-111111111111",
    "destination_account_id": "22222222-2222-2222-2222-222222222222",
    "amount": "1500.50",
    "currency": "ARS",
    "reference": "Pago servicio #4821"
  }'
```

## Correrlo en local

Solo hace falta Docker.

```bash
git clone https://github.com/GastonPaez/core-ledger-service.git
cd core-ledger-service
cp .env.example .env        # opcional
docker compose up --build -d
```

Levanta la API, Postgres y Redis, y corre las migraciones. Swagger queda en `http://localhost:8000/docs`.

## Tests

Hay tests unitarios y tests de integración contra un Postgres real. Después de cada escenario se revisa directamente en la base que el saldo de cada cuenta sea igual a la suma de sus asientos y que el total del ledger dé cero.

Los escenarios que más me interesaban:

- **Doble gasto:** una cuenta con 1000 recibe 50 transferencias simultáneas de 100. Tienen que pasar exactamente 10, las otras 40 tienen que devolver `422` y el saldo final tiene que ser 0.
- **Reintentos:** 10 requests simultáneos con el mismo payload y la misma clave. La transferencia se ejecuta una sola vez y las 10 respuestas traen el mismo `transaction_id`.
- **Clave reusada:** la misma clave con otro monto devuelve `409`.
- **A → B y B → A al mismo tiempo:** no se producen deadlocks.
- **Reversas simultáneas:** 10 reversas de la misma transacción y solo una pasa.
- **La base se defiende sola:** un `UPDATE` sobre el ledger falla, y una transacción desbalanceada falla en el `COMMIT`.

```bash
docker compose exec api pytest -v
docker compose exec api ruff check .
docker compose exec api mypy app
```

En GitHub Actions la suite corre dos veces: con Redis y sin Redis.

## Deploy

Corre gratis en Google Cloud Run, con Postgres en Neon, Redis en Upstash y CI/CD en GitHub Actions. La autenticación con Google es por Workload Identity Federation, así que no hay claves JSON guardadas en ningún lado. Cada push a `main` que pasa la CI construye la imagen, aplica las migraciones y despliega.

El paso a paso está en [DEPLOY.md](DEPLOY.md).

## Documentación

En [`docs/`](docs/README.md) está el detalle de cada parte:

- [Arquitectura de la aplicación](docs/arquitectura.md)
- [Modelo de datos](docs/modelo-de-datos.md)
- [Flujos (diagramas de secuencia)](docs/flujos.md)
- [Idempotencia y concurrencia](docs/idempotencia-y-concurrencia.md)
- [Arquitectura de deploy](docs/arquitectura-deploy.md)
- [Testing](docs/testing.md)
- [Decisiones de diseño](docs/decisiones.md)

## Si tuviera que escalarlo

Si el volumen creciera mucho, esto es lo que cambiaría primero:

1. **Outbox + una cola (Kafka o RabbitMQ)**, para publicar eventos como `TransferCompleted` sin meter notificaciones ni antifraude en el camino crítico.
2. **Particionar `ledger_entries` por fecha**, para que los inserts y los índices no se degraden con los años.
3. **Una conciliación nocturna** que compare `account_balances` contra la suma histórica del ledger.
4. **Repartir la cuenta de settlement.** Hoy todos los depósitos de una misma moneda bloquean la misma fila. Con mucho tráfico conviene dividirla en N subcuentas.

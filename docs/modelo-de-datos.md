# Modelo de datos

Cinco tablas. La idea central es que `ledger_entries` es el registro contable de verdad y todo lo demás se puede reconstruir o verificar a partir de él.

## Diagrama

```mermaid
erDiagram
    accounts ||--|| account_balances : "tiene"
    accounts ||--o{ ledger_entries : "recibe"
    transactions ||--|{ ledger_entries : "genera"
    transactions |o--o| transactions : "revierte a"

    accounts {
        uuid id PK
        string owner_id
        string currency "ISO 4217"
        string type "USER_WALLET | SETTLEMENT | SYSTEM_FEE"
        string status "ACTIVE | FROZEN | CLOSED"
        timestamptz created_at
    }
    account_balances {
        uuid account_id PK,FK
        numeric available_amount "NUMERIC(20,4)"
        numeric held_amount "NUMERIC(20,4), >= 0"
        int version
        timestamptz updated_at
    }
    transactions {
        uuid id PK
        string type "DEPOSIT | TRANSFER | REVERSAL"
        string status "COMPLETED | FAILED"
        numeric amount "> 0"
        string currency
        string reference
        uuid parent_transaction_id FK "solo en reversas"
        timestamptz created_at
    }
    ledger_entries {
        bigint id PK "identity"
        uuid transaction_id FK
        uuid account_id FK
        string direction "DEBIT | CREDIT"
        numeric amount "> 0"
        string currency
        timestamptz created_at
    }
    idempotency_keys {
        string key PK
        string endpoint
        string request_hash "SHA-256"
        string status "IN_PROGRESS | COMPLETED"
        int response_code
        jsonb response_body
        timestamptz created_at
        timestamptz completed_at
    }
```

`idempotency_keys` no tiene claves foráneas. Guarda la respuesta HTTP tal cual, no una referencia a la transacción, porque también tiene que poder guardar errores, que no generan transacción.

## Las tablas

### `accounts`

Identidad de la cuenta. No guarda el saldo.

- `type` distingue las billeteras de usuario de las cuentas internas. Solo las `USER_WALLET` pueden recibir depósitos y transferencias desde la API.
- `status`: una cuenta `FROZEN` no puede operar, pero sí se pueden revertir transacciones que la involucren. Una `CLOSED` no admite nada.

### `account_balances`

El saldo materializado. Está en una tabla aparte para separar los datos de la cuenta, que casi nunca cambian, del saldo, que cambia en cada movimiento.

- `available_amount` puede ser negativo solo en cuentas que no son `USER_WALLET`. Esa regla la aplica el código, no la base, porque la cuenta de settlement sí necesita quedar en negativo.
- `version` se incrementa en cada movimiento. Hoy sirve para auditoría; si algún día se quisiera pasar a locking optimista, ya está.

### `transactions`

La operación lógica: "Alicia le transfirió 1500 a Bob". No tiene montos por cuenta; eso está en los asientos.

- Las reversas apuntan a la original con `parent_transaction_id`.
- Un CHECK obliga a que **solo** las reversas tengan padre, y que todas las reversas lo tengan.
- Un índice único parcial (`WHERE type = 'REVERSAL'`) sobre `parent_transaction_id` impide que exista más de una reversa por transacción.

### `ledger_entries`

Los asientos contables. Cada transacción genera al menos dos: un `DEBIT` y un `CREDIT` por el mismo monto.

- El `id` es un `BIGINT` autoincremental. Sirve como cursor de paginación y además ordena los asientos en el tiempo sin depender del reloj.
- El índice `(account_id, id)` hace que el historial paginado de una cuenta sea una lectura de índice, sin ordenar en memoria.
- Los montos siempre son positivos. La dirección está en `direction`, no en el signo.

### `idempotency_keys`

Una fila por cada `Idempotency-Key` recibida en un endpoint que mueve plata.

- `request_hash` es el SHA-256 del endpoint más el payload serializado con las claves ordenadas. Si llega la misma clave con otro contenido, se responde `409`.
- `response_body` guarda la respuesta exacta, sea éxito o error, para devolverla igual en cada reintento.

## Reglas que hace cumplir la base

El código ya valida todo esto, pero la base lo vuelve a controlar. Si mañana alguien escribe un script que va directo a Postgres, o hay un bug en el código, la base no deja que el ledger quede inconsistente.

### El ledger no se puede modificar

```sql
CREATE TRIGGER ledger_entries_immutable
BEFORE UPDATE OR DELETE ON ledger_entries
FOR EACH ROW EXECUTE FUNCTION forbid_ledger_mutation();
```

Cualquier `UPDATE` o `DELETE` sobre `ledger_entries` falla. Para corregir algo hay que hacer una reversa.

### Cada transacción tiene que balancear

```sql
CREATE CONSTRAINT TRIGGER ledger_entries_balanced
AFTER INSERT ON ledger_entries
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION assert_transaction_balanced();
```

Es un trigger diferido: no se evalúa en cada `INSERT`, sino en el `COMMIT`. Para ese momento todos los asientos de la transacción ya están insertados, y la función verifica que créditos menos débitos dé cero. Si no da, el `COMMIT` falla y no queda nada escrito.

Tiene que ser diferido porque los asientos se insertan de a uno. Si se verificara fila por fila, el primer asiento siempre fallaría, porque todavía no tiene su contrapartida.

### Otras validaciones

| Regla | Dónde |
|---|---|
| Moneda de 3 letras mayúsculas | CHECK en `accounts` |
| Montos mayores a cero | CHECK en `transactions` y `ledger_entries` |
| `held_amount >= 0` | CHECK en `account_balances` |
| Valores válidos de tipo, estado y dirección | CHECK en cada tabla |
| Reversa ⇔ tiene padre | CHECK en `transactions` |
| Una sola reversa por transacción | Índice único parcial |

## Invariantes

Estas condiciones se verifican después de cada test de integración (ver [testing.md](testing.md)):

1. Para cada cuenta, `available_amount` es igual a la suma de sus créditos menos sus débitos en el ledger.
2. La suma de todos los asientos de todo el ledger es cero.
3. Ninguna `USER_WALLET` tiene saldo negativo.

## La cuenta de settlement

Un depósito trae plata de afuera del sistema, así que necesita una contrapartida adentro. Para eso existe una cuenta `SETTLEMENT` por moneda:

```text
Depósito de 5000 ARS a Alicia
  DEBIT   settlement ARS   5000    → su saldo baja a -5000
  CREDIT  wallet Alicia    5000    → su saldo sube a 5000
```

El saldo negativo de la settlement representa cuánta plata entró al sistema en esa moneda. Su `id` es un UUIDv5 calculado a partir de la moneda, así que siempre es el mismo. Se crea la primera vez que hace falta con `INSERT ... ON CONFLICT DO NOTHING`, y si dos depósitos la crean al mismo tiempo no pasa nada.

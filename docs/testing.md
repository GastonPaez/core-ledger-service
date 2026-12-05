# Testing

Los bugs que más me preocupan en un ledger no aparecen con un request a la vez. Aparecen cuando llegan 50 juntos. Por eso la mitad de los tests de integración disparan requests en paralelo contra un Postgres real.

## Tipos de test

| Archivo | Qué prueba | Necesita base |
|---|---|---|
| `tests/test_unit.py` | Validación de montos y monedas, hash de idempotencia, normalización de URLs, IP del cliente para el rate limit | No |
| `tests/test_api.py` | Cada endpoint, los errores, las reversas, la paginación y las reglas de la base | Sí |
| `tests/test_concurrency.py` | Doble gasto, reintentos simultáneos, deadlocks, carreras | Sí |

Son 51 tests en total.

Entre los unitarios hay uno que manda un `X-Forwarded-For` con IPs inventadas adelante (`6.6.6.6, 7.7.7.7, 203.0.113.7`) y verifica que el rate limit use la IP real, no las falsas.

## Por qué contra Postgres real y no con mocks

Lo que se está probando es justamente el comportamiento de la base: `FOR UPDATE`, el índice único que frena el segundo `INSERT`, el trigger diferido que se evalúa en el `COMMIT`. Un mock o SQLite no tienen nada de eso, así que el test pasaría sin probar nada.

En local, la base la levanta Docker Compose (hay una `ledger_test` aparte de la de desarrollo). En la CI, es un servicio de GitHub Actions.

## Cómo corren

```text
pytest
  └─ fixture "database" (una vez por sesión)
       ├─ verifica que la base responda
       │    ├─ no responde y REQUIRE_DB=1  → falla
       │    └─ no responde                 → saltea los tests de integración
       └─ alembic upgrade head
  └─ fixture "client" (en cada test)
       ├─ TRUNCATE de todas las tablas
       ├─ FLUSHDB en Redis
       └─ cliente httpx contra la app en memoria (ASGITransport)
```

Los tests usan la app real a través de `httpx`, sin levantar un servidor. Cada request pasa por el middleware, las dependencias, la validación, la idempotencia y la base, igual que en producción.

`REQUIRE_DB=1` existe para la CI. En local es cómodo que, si no hay base, los tests de integración se salteen y los unitarios corran igual. En la CI eso sería peligroso: la suite podría quedar en verde sin haber probado nada.

## Invariantes

Después de cada escenario de integración, `assert_ledger_consistent()` va directo a la base y verifica:

1. Para cada cuenta, el saldo en `account_balances` es igual a créditos menos débitos en `ledger_entries`.
2. La suma de todo el ledger es cero.

Esto agarra bugs que la respuesta HTTP no muestra. Por ejemplo, un saldo que se actualizó sin su asiento, o un asiento que quedó sin su contrapartida.

## Escenarios de concurrencia

### Doble gasto

Una cuenta con 1000 recibe 50 transferencias simultáneas de 100.

- Pasan exactamente 10 (`201`).
- Las otras 40 devuelven `422 insufficient_funds`.
- El saldo final es 0 y el destino tiene 1000.

Si el bloqueo no funcionara, pasarían más de 10 y el origen quedaría en negativo.

### Reintentos simultáneos

10 requests idénticos, con la misma `Idempotency-Key`, al mismo tiempo.

- Los 10 devuelven `201` con el mismo `id`.
- Exactamente uno trae `Idempotent-Replayed: false`.
- En la base hay una sola transferencia y el saldo bajó una sola vez.

### Clave reusada

La misma clave con otro monto devuelve `409 idempotency_key_reused`, y el saldo refleja solo la primera operación.

### Transferencias cruzadas

25 transferencias A→B y 25 B→A, todas al mismo tiempo, con un timeout de 60 segundos.

- Las 50 pasan.
- Los saldos terminan donde empezaron.
- Ningún deadlock. Si el orden de bloqueo no fuera determinista, Postgres mataría alguna de las transacciones o el test se colgaría hasta el timeout.

### Primera creación de la settlement

10 depósitos en BRL al mismo tiempo, cuando todavía no existe la cuenta de settlement de BRL. Los 10 pasan y en la base hay una sola settlement de BRL.

### Reversas simultáneas

10 reversas de la misma transacción al mismo tiempo. Una devuelve `201` y nueve devuelven `409`. El saldo vuelve exactamente al valor anterior a la transferencia.

## Garantías de la base

Dos tests saltean la API y van directo a Postgres, para comprobar que la base se defiende sola:

- Un `UPDATE` sobre `ledger_entries` falla por el trigger de inmutabilidad.
- Una transacción con un solo asiento (desbalanceada) falla en el `COMMIT` por el trigger diferido.

## Con Redis y sin Redis

En GitHub Actions toda la suite corre dos veces. La segunda vez, con `TEST_REDIS_URL` vacío, así que la app arranca sin Redis. Todos los escenarios de arriba tienen que dar el mismo resultado, porque la corrección depende de Postgres, no de Redis.

Para reproducirlo en local:

```bash
docker compose exec api pytest -v                      # con Redis
docker compose exec -e TEST_REDIS_URL= api pytest -v   # sin Redis
```

## Calidad estática

```bash
docker compose exec api ruff check .
docker compose exec api ruff format --check .
docker compose exec api mypy app
```

mypy corre en modo strict: no se permiten funciones sin tipos ni `Any` implícitos.

## Lo que no está cubierto

- **Carga sostenida.** Los tests prueban corrección bajo concurrencia, no rendimiento. Una prueba de carga con k6 o Locust contra un entorno dedicado sería el paso siguiente.
- **Fallas a mitad de camino**, como que se corte la conexión justo entre el `UPDATE` y el `COMMIT`. Postgres garantiza la atomicidad, pero no hay un test que lo provoque a propósito.
- **Tests contra producción.** Los tests de estrés corren en la CI, nunca contra el entorno desplegado. Eso mantiene el costo en cero y evita ensuciar datos reales.

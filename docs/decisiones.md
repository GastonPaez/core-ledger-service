# Decisiones de diseño

Cada decisión está con el contexto, lo que elegí, lo que descarté y lo que cuesta. Las ordené de la más fundamental a la más operativa.

---

## 1. Ledger de partida doble en lugar de un campo `balance`

**Contexto.** Lo más simple es una columna `balance` que se suma y se resta. El problema es que no deja rastro: si el saldo está mal, no hay forma de saber cuándo ni por qué.

**Decisión.** Cada movimiento genera asientos `DEBIT` y `CREDIT` en una tabla de solo inserción. El saldo se puede reconstruir sumando los asientos.

**Descarté:**
- *Campo `balance` más tabla de auditoría.* La auditoría es un registro aparte que puede desincronizarse del saldo. En partida doble, los asientos son el dato.
- *Event sourcing completo.* Resuelve lo mismo pero con mucha más infraestructura (event store, proyecciones, versionado de eventos). Para este alcance era excesivo.

**Costo.** Cada operación escribe más filas, y el ledger crece sin límite. Esto último está anotado en el punto 9.

---

## 2. Saldos materializados además del ledger

**Contexto.** Si el saldo se calcula sumando el ledger, consultarlo se vuelve más lento a medida que la cuenta tiene más historia. Peor: para validar "¿tiene saldo suficiente?" habría que sumar bajo lock.

**Decisión.** `account_balances` guarda el saldo actual y se actualiza **en la misma transacción** que los asientos.

**Descarté:**
- *Calcular siempre desde el ledger.* Es correcto pero se degrada con el tiempo.
- *Vista materializada que se refresca cada tanto.* Queda desactualizada justo cuando importa, al validar fondos.

**Costo.** Hay dos fuentes que tienen que coincidir. Los tests lo verifican después de cada escenario, y una conciliación periódica lo haría en producción.

---

## 3. Bloqueo pesimista en lugar de optimista

**Contexto.** Hay que evitar que dos operaciones gasten el mismo saldo.

**Decisión.** `SELECT ... FOR UPDATE` sobre las cuentas involucradas, en orden ascendente de id y de a una fila por vez.

**Descarté:**
- *Locking optimista (columna `version` y reintento si cambió).* Funciona bien con poca contención, pero en una billetera la contención sobre la misma cuenta es el caso que importa. Con 50 requests sobre una cuenta, el optimista genera decenas de reintentos; el pesimista hace que esperen en fila.
- *Aislamiento `SERIALIZABLE`.* Postgres detecta los conflictos y aborta una de las transacciones, así que también obliga a reintentar, con menos control sobre cuál falla.
- *Locks distribuidos en Redis.* Agregan un punto de falla y no reemplazan a la transacción de la base. Si Redis dice "tenés el lock" y la base falla, igual hay que manejarlo.

**Costo.** Las operaciones sobre la misma cuenta se serializan. Para una billetera de usuario no es un problema, porque nadie hace cientos de transferencias por segundo. Para la cuenta de settlement sí puede serlo (punto 9).

---

## 4. Idempotencia en la misma transacción que el movimiento

**Contexto.** Los reintentos son inevitables: timeouts, reintentos del gateway, doble clic.

**Decisión.** La `Idempotency-Key` se inserta en Postgres con `ON CONFLICT DO NOTHING`, dentro de la misma transacción que los asientos. La respuesta, sea éxito o error, se guarda con la clave.

**Descarté:**
- *Idempotencia solo en Redis.* Si Redis guarda "esta clave ya se procesó" pero la transacción de la base falla, o al revés, quedan desincronizados. Solo es seguro si los dos se confirman juntos, y eso solo pasa si están en la misma base.
- *Clave guardada en una transacción aparte.* Mismo problema: entre los dos `COMMIT` hay una ventana donde uno existe sin el otro.
- *No guardar los errores.* Un reintento de una transferencia rechazada podría pasar después si en el medio entró un depósito. El cliente vería que una operación "fallida" terminó ejecutándose.

**Costo.** La tabla `idempotency_keys` crece con cada operación. En producción habría que purgar claves viejas, por ejemplo las de más de 30 días.

---

## 5. Redis opcional, nunca necesario para la corrección

**Contexto.** Redis es útil para rate limiting y para que los reintentos simultáneos no ocupen conexiones a la base. Pero cada dependencia es un punto de falla.

**Decisión.** Toda la lógica que depende de Redis falla abierta: si Redis no responde, el rate limit deja pasar y la idempotencia sigue funcionando a través de Postgres. La CI corre todo sin Redis para comprobarlo.

**Descarté:**
- *Redis obligatorio.* Una caída de Redis tiraría la API, aunque Postgres esté perfecto.
- *Sin Redis.* Sin él, 10 reintentos simultáneos ocupan las 10 conexiones del pool esperando en el índice único, y el resto del tráfico se queda sin conexión.

**Costo.** Sin Redis no hay rate limiting. Es una degradación aceptable, porque el servicio sigue siendo correcto.

---

## 6. `Decimal` y strings, nunca `float`

**Contexto.** `0.1 + 0.2 != 0.3` en punto flotante. En plata, eso son centavos que aparecen o desaparecen.

**Decisión.** La API rechaza montos que llegan como número JSON con decimales y exige strings (`"1500.50"`). Se opera con `Decimal` y se guarda como `NUMERIC(20, 4)`.

**Descarté:**
- *Enteros en centavos.* Es una opción muy usada y válida, pero obliga a conocer los decimales de cada moneda (el peso chileno no tiene, otras monedas tienen tres) y complica las conversiones. Con 4 decimales fijos alcanza para todas las monedas soportadas.
- *Aceptar `float` y redondear.* Para cuando llega al servidor, el valor ya perdió precisión en el parseo del JSON.

**Costo.** Los clientes tienen que mandar strings, que es menos natural. El error de validación lo explica.

---

## 7. Reversas como transacciones nuevas

**Contexto.** A veces hay que deshacer una operación.

**Decisión.** Una reversa crea una transacción nueva, vinculada a la original, con los asientos invertidos. La original nunca se toca. Un índice único parcial impide revertir dos veces.

**Descarté:**
- *Borrar o marcar como anulada la original.* Rompe la inmutabilidad y pierde el rastro de que la operación existió.

**Costo.** Revertir una transferencia exige que el destino todavía tenga el dinero. Si ya lo gastó, la reversa se rechaza. Es lo correcto desde el punto de vista contable, pero en un producto real haría falta un flujo de cobranza o un saldo negativo autorizado.

---

## 8. Invariantes también en la base

**Contexto.** El código valida todo, pero el código tiene bugs, y no todo el acceso a la base pasa por el código: hay scripts, migraciones y consultas manuales.

**Decisión.** Triggers y constraints que repiten las reglas críticas: el ledger no se puede modificar, cada transacción tiene que balancear en el `COMMIT`, los montos son positivos y hay una sola reversa por transacción.

**Descarté:**
- *Confiar solo en el código.* Un `UPDATE` manual mal hecho en producción podría romper el ledger sin que nadie se entere.

**Costo.** La lógica queda en dos lugares, y el trigger de balance hace una consulta extra por asiento en el `COMMIT`. Para el volumen de este proyecto es despreciable.

---

## 9. Lo que dejé para después

Decisiones conscientes de no resolver ahora, porque no hacían falta para este alcance:

| Tema | Hoy | Cuándo cambiarlo | Cómo |
|---|---|---|---|
| Cuenta de settlement | Una por moneda. Todos los depósitos bloquean la misma fila. | Cuando los depósitos simultáneos en una moneda generen espera visible | Repartirla en N subcuentas y elegir una al azar o por hash |
| Tamaño del ledger | Una tabla única | Decenas de millones de filas | Particionar por `created_at` |
| Eventos | No hay | Cuando otros sistemas necesiten enterarse de los movimientos | Outbox pattern + Kafka o RabbitMQ |
| Conciliación | Solo en los tests | En producción | Job nocturno que compare saldos contra el ledger |
| Claves de idempotencia | Se guardan para siempre | Cuando la tabla pese | Purgar las de más de N días |
| Rate limit | Primera IP de `X-Forwarded-For`, que el cliente puede falsificar | Antes de exponerlo a tráfico real | Usar la IP que agrega el balanceador de Google, o Cloud Armor |
| Retenciones | `held_amount` existe pero no se usa | Si aparecen pagos en dos pasos | Endpoints de autorizar y capturar |

---

## 10. Infraestructura gratuita

**Contexto.** Quería que el proyecto se pudiera ver funcionando sin pagar nada, y que la forma de desplegarlo fuera la misma que usaría en un trabajo.

**Decisión.** Cloud Run, Neon, Upstash y GitHub Actions, con Workload Identity Federation y secretos en Secret Manager. El detalle está en [arquitectura-deploy.md](arquitectura-deploy.md).

**Descarté:**
- *Render o Railway.* Más simples, pero sus planes gratis cambian seguido, suspenden servicios inactivos o tienen límites de horas.
- *AWS.* El free tier de RDS y EC2 dura 12 meses y es fácil pasarse sin darse cuenta.
- *Oracle Cloud Always Free.* Generoso, pero es una VM que hay que mantener: parches, Docker y certificados.

**Costo.** Arranque en frío de unos segundos, y dependencia de tres proveedores distintos.

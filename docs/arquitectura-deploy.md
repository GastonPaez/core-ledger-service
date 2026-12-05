# Arquitectura de deploy

Cómo está montado el servicio en producción y por qué. Los comandos para armarlo están en [DEPLOY.md](../DEPLOY.md); acá está el diseño.

El objetivo era que costara cero sin resignar nada que en una empresa se consideraría básico: deploy automático, migraciones versionadas, secretos fuera del código y nada de claves de larga duración.

## Infraestructura

```mermaid
flowchart TB
    subgraph Internet
        U[Cliente]
    end

    subgraph GCP["Google Cloud · us-central1"]
        CR[Cloud Run<br/>core-ledger<br/>0 a 1 instancia]
        SM[Secret Manager<br/>database-url · redis-url · api-key]
        AR[Artifact Registry<br/>últimas 3 imágenes]
        RSA([ledger-runtime])
    end

    subgraph Neon["Neon · AWS us-east-2"]
        PGP[PgBouncer<br/>-pooler]
        PG[(PostgreSQL)]
    end

    subgraph Upstash["Upstash · GCP us-central1"]
        RD[(Redis)]
    end

    U -->|HTTPS| CR
    CR -. corre como .-> RSA
    RSA -->|lee| SM
    CR -->|TLS| PGP --> PG
    CR -->|TLS| RD
    AR -->|imagen| CR
```

| Pieza | Servicio | Por qué ese |
|---|---|---|
| API | Cloud Run | Escala a cero, cobra por uso y el free tier es permanente, no una prueba de 12 meses |
| Postgres | Neon | Postgres de verdad (triggers, `FOR UPDATE`, constraints diferidos), gratis y sin tarjeta |
| Redis | Upstash | Redis por TLS con plan gratis. Está en la misma región que Cloud Run. |
| Imágenes | Artifact Registry | Está en la misma red que Cloud Run y tiene limpieza automática |
| Secretos | Secret Manager | Cloud Run los inyecta como variables de entorno sin que pasen por el repo |

### Configuración de Cloud Run

| Parámetro | Valor | Motivo |
|---|---|---|
| `--min-instances` | 0 | Sin tráfico no hay instancias encendidas y no consume |
| `--max-instances` | 1 | Pone un techo al costo, y además una sola instancia con un pool chico no satura a Neon |
| `--concurrency` | 40 | Requests simultáneos por instancia. Con un pool de 10 conexiones, el resto espera en la cola del pool o en Redis. |
| `--cpu` / `--memory` | 1 / 512 Mi | Alcanza para FastAPI con un pool chico |
| `--cpu-boost` | sí | Más CPU durante el arranque, para acortar el arranque en frío |

El costo de `min-instances 0` es que la primera request después de un rato sin uso tarda unos segundos: Cloud Run levanta el contenedor y Neon despierta el cómputo. Para una demo me pareció razonable.

### Dos URLs de Neon

| URL | La usa | Por qué |
|---|---|---|
| Pooled (`-pooler`) | La API | Muchas conexiones cortas que PgBouncer multiplexa. Es el camino normal de los requests. |
| Direct | Alembic | Las migraciones usan DDL y locks de sesión, que PgBouncer en modo transacción no soporta bien |

La app detecta el `-pooler` en el host y apaga la caché de prepared statements de asyncpg. Si no lo hiciera, aparecerían errores intermitentes de `prepared statement does not exist`, porque cada transacción puede caer en una conexión distinta del servidor.

## Pipeline de CI/CD

```mermaid
flowchart LR
    P[git push main] --> CI

    subgraph CI["CI · ci.yml"]
        Q[quality<br/>ruff · format · mypy]
        T1[tests<br/>con Redis]
        T2[tests<br/>sin Redis]
        D[docker build]
    end

    CI -->|todo verde| DEP

    subgraph DEP["Deploy · deploy.yml"]
        A[OIDC → Google] --> B[build + push imagen]
        B --> M[alembic upgrade head]
        M --> R[gcloud run deploy]
        R --> S[smoke test /health/ready]
    end
```

### CI

Corre en cada push y en cada pull request:

- **quality**: Ruff (lint y formato) y mypy en modo strict.
- **tests**: una matriz con dos variantes, con Postgres y Redis como servicios de GitHub Actions. Una corre la suite con Redis y la otra sin Redis. `REQUIRE_DB=1` hace que los tests de integración fallen si no hay base, en lugar de saltearse en silencio.
- **docker build**: construye la imagen de runtime para detectar errores del Dockerfile antes del deploy.

### Deploy

Se dispara con `workflow_run` cuando la CI termina bien en `main`, o a mano con `workflow_dispatch`:

1. **Autenticación** con Workload Identity Federation (explicada abajo).
2. **Build y push** de la imagen, etiquetada con los primeros 12 caracteres del commit. Cada imagen se puede rastrear hasta su código.
3. **Migraciones** con Alembic contra la URL directa de Neon, antes del deploy.
4. **Deploy** de la nueva revisión en Cloud Run, con los secretos montados desde Secret Manager.
5. **Smoke test**: `curl` a `/health/ready` con reintentos. Si Postgres no responde, el job falla.

`concurrency: deploy-production` evita que dos deploys corran al mismo tiempo. Si hacés dos pushes seguidos, el segundo espera al primero.

### Por qué migrar antes de desplegar

Hay dos órdenes posibles y los dos tienen un momento de incompatibilidad:

- **Migrar primero**: durante unos segundos, la versión vieja del código corre contra el esquema nuevo.
- **Desplegar primero**: la versión nueva arranca contra un esquema viejo y falla.

El primero es manejable si las migraciones son compatibles hacia atrás: se agregan columnas o tablas, y se sacan recién en un deploy posterior (el patrón expand/contract). El segundo no tiene arreglo. Por eso el pipeline migra primero.

## Identidades y permisos

```mermaid
flowchart LR
    GH[GitHub Actions<br/>de tu repo] -->|token OIDC| WIF[Workload Identity<br/>Pool github]
    WIF -->|si repository = tu repo| DSA([ledger-deployer])
    DSA -->|run.admin| CR[Cloud Run]
    DSA -->|artifactregistry.writer| AR[Artifact Registry]
    DSA -->|serviceAccountUser| RSA([ledger-runtime])
    RSA -->|secretAccessor| SM[Secret Manager<br/>3 secretos]
```

| Cuenta | Quién la usa | Puede | No puede |
|---|---|---|---|
| `ledger-deployer` | GitHub Actions | Desplegar en Cloud Run, subir imágenes, asignar `ledger-runtime` a un servicio | Leer secretos, tocar IAM, crear recursos |
| `ledger-runtime` | El contenedor | Leer los 3 secretos | Nada más |

El deployer **no** puede leer los secretos. Puede decirle a Cloud Run "corré este servicio como `ledger-runtime`", y es Cloud Run el que lee los secretos al arrancar el contenedor. Si alguien comprometiera el pipeline, podría desplegar código, pero no extraer las credenciales de la base directamente.

### Workload Identity Federation

La forma clásica de autenticar GitHub Actions contra Google es crear una clave JSON de una service account y guardarla como secreto de GitHub. El problema es que esa clave no vence: si se filtra, sirve para siempre hasta que alguien la revoque a mano.

Con WIF no hay ninguna clave:

1. GitHub emite un token OIDC firmado para ese job puntual. El token dice de qué repo, rama y workflow viene.
2. Google valida la firma contra el emisor de GitHub y revisa la condición `assertion.repository == 'GastonPaez/tu-repo'`.
3. Si coincide, entrega credenciales temporales de `ledger-deployer`, que duran alrededor de una hora.

Un fork del repo genera tokens con otro `repository`, así que Google los rechaza.

## Secretos

| Secreto | Dónde vive | Quién lo lee |
|---|---|---|
| `database-url` (Neon pooled) | Secret Manager | `ledger-runtime`, al arrancar el contenedor |
| `redis-url` (Upstash) | Secret Manager | `ledger-runtime` |
| `api-key` | Secret Manager | `ledger-runtime` |
| `DATABASE_URL_DIRECT` (Neon direct) | GitHub environment secret | El job de deploy, para correr Alembic |

Ninguno pasa por el repo ni por la imagen Docker. El deploy referencia la versión `latest` de cada secreto, así que para rotar uno alcanza con agregar una versión y volver a desplegar.

## Control de costos

| Riesgo | Qué lo limita |
|---|---|
| Que alguien sature la URL | `max-instances 1` y el rate limit por IP |
| Que se acumulen imágenes | La política de limpieza deja las últimas 3 (cerca de 450 MB de los 500 MB gratis) |
| Que se acumulen versiones de secretos | Destruir las versiones viejas al rotar (el límite es 6 activas) |
| Que suba el gasto sin enterarte | Alerta de presupuesto de USD 1 al 50, 90 y 100 % |
| Que Neon o Upstash se pasen del plan | No cobran: dejan de responder. Si se cae Redis, la API sigue funcionando. |

## Rollback

Cada deploy crea una revisión nueva en Cloud Run, y las anteriores quedan disponibles. Volver atrás es mover el tráfico:

```bash
gcloud run services update-traffic core-ledger --region us-central1 --to-revisions=<REVISION>=100
```

Esto no deshace migraciones. Si el problema es una migración, primero `alembic downgrade` y después mover el tráfico. Por eso conviene que las migraciones sean chicas y compatibles hacia atrás.

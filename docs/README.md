# Documentación

El README de la raíz da el panorama general. Acá está el detalle, por tema.

| Documento | Qué tiene |
|---|---|
| [arquitectura.md](arquitectura.md) | Cómo está organizado el código, qué hace cada capa y por dónde pasa un request |
| [modelo-de-datos.md](modelo-de-datos.md) | Las tablas, cómo se relacionan y qué reglas hace cumplir la propia base |
| [flujos.md](flujos.md) | Diagramas de secuencia de depósito, transferencia y reversa |
| [idempotencia-y-concurrencia.md](idempotencia-y-concurrencia.md) | Cómo se evitan el doble gasto, las transferencias duplicadas y los deadlocks |
| [arquitectura-deploy.md](arquitectura-deploy.md) | La infraestructura en Google Cloud, el pipeline de CI/CD y quién tiene permiso para qué |
| [testing.md](testing.md) | Qué se prueba, cómo y por qué hay tests que corren 50 requests a la vez |
| [decisiones.md](decisiones.md) | Las decisiones de diseño importantes, con las alternativas que descarté |

Para desplegar, la guía es [DEPLOY.md](../DEPLOY.md).

Los diagramas están en Mermaid. GitHub los muestra como gráficos; si los abrís en otro editor vas a ver el texto.

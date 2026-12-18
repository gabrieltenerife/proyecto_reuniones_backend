# Backend de procesamiento de reuniones

El backend descarga de Supabase Storage el audio asociado a una reunión, identifica hablantes y genera una transcripción y un resumen con OpenAI. Actualiza la fila existente de `Docs`; no crea una reunión nueva.

## Flujo actual

```text
Docs.audio_path ──► Supabase Storage (meeting-audios)
                              │
                              ▼
                     app/procesador.py
                              │
                              ├──► Docs.transcripcion
                              ├──► Docs.texto_bruto
                              └──► Docs.texto_resumido
```

El frontend primero sube el archivo al bucket `meeting-audios` y guarda su ruta en `Docs.audio_path`. Después llama al endpoint de procesamiento con el ID de esa fila.

## Requisitos

- Python 3 instalado.
- Una clave de API de OpenAI con acceso al modelo de transcripción utilizado por el proyecto.
- Un proyecto de Supabase con una tabla `Docs` y las columnas `id`, `audio_path`, `texto_bruto`, `texto_resumido`, `transcripcion`, `workspace_id`, `state` y `step`.
- Las tablas `themes` (`id`, `workspace_id`, `name`, `description`, `created_at`) y `doc_themes` (`doc_id`, `theme_id`, `evidence`, `created_at`, con clave primaria `doc_id` + `theme_id`).
- Un bucket privado de Supabase Storage llamado `meeting-audios` (o el nombre configurado en `SUPABASE_STORAGE_BUCKET`).
- Conexión a Internet al ejecutar la transcripción.

## Instalación

Desde la carpeta raíz del repositorio, crea y activa un entorno virtual:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

En macOS o Linux, la activación es:

```bash
source .venv/bin/activate
```

Instala las dependencias:

```bash
python -m pip install openai python-dotenv supabase fastapi uvicorn livekit-api boto3
```

## Configuración

1. Copia `.env.example` como `.env` en la raíz del proyecto.
2. Completa tus credenciales y ajusta los valores necesarios:

    ```dotenv
    OPENAI_API_KEY=tu_clave_de_api
    SUPABASE_URL=https://vxagataaejcqsrojdniw.supabase.co
    SUPABASE_SECRET_KEY=tu_clave_secreta_nueva
    REUNIONES_API_KEY=una_clave_larga_aleatoria
    SUPABASE_STORAGE_BUCKET=meeting-audios
    OPENAI_SUMMARY_MODEL=gpt-6-luna
    LIVEKIT_URL=wss://livekit.midominio.com
    LIVEKIT_API_KEY=tu_api_key_de_livekit
    LIVEKIT_API_SECRET=tu_api_secret_de_livekit
    # Grabación con Egress en Supabase Storage mediante su protocolo S3.
    SUPABASE_S3_ENDPOINT=https://tu-proyecto.storage.supabase.co/storage/v1/s3
    SUPABASE_S3_REGION=tu_region
    SUPABASE_S3_ACCESS_KEY=tu_access_key_s3
    SUPABASE_S3_SECRET_KEY=tu_secret_key_s3
    EGRESS_EC2_INSTANCE_ID=i-xxxxxxxxxxxxxxxxx
    AWS_REGION=tu_region_aws
    # Solo si el backend no obtiene las credenciales AWS de un rol IAM:
    AWS_ACCESS_KEY_ID=tu_access_key_aws
    AWS_SECRET_ACCESS_KEY=tu_secret_key_aws
    LIVEKIT_WEBHOOK_URL=https://tu-backend.example/webhooks/livekit
    EGRESS_IDLE_SHUTDOWN_DELAY_SECONDS=60
    # Opcional: orígenes web permitidos, separados por comas.
    CORS_ORIGINS=https://tu-frontend.example
    ```

No compartas ni subas `.env` al repositorio. La clave secreta de Supabase y la clave de OpenAI solo deben usarse en este backend. El audio se envía a OpenAI para su transcripción.

## Uso

Arranca la API desde la raíz del proyecto:

```powershell
python -m uvicorn app.api:app --host 0.0.0.0 --port 8000
```

Después de subir el audio y guardar `audio_path`, el frontend solicita el procesamiento. La API responde `202` de inmediato y procesa la reunión en segundo plano:

```js
const apiBase = API_URL.replace(/\/+$/, "");
const headers = { "X-API-Key": API_KEY, "ngrok-skip-browser-warning": "1" };

const respuesta = await fetch(`${apiBase}/reuniones/${meetingId}/procesar`, {
  method: "POST",
  headers,
});
if (!respuesta.ok) {
  throw new Error(await respuesta.text());
}
```

Para saber cuándo termina, consulta el estado:

```http
GET /reuniones/{meeting_id}/estado
X-API-Key: una_clave_larga_aleatoria
```

```json
{"id": 123, "state": "En proceso", "step": "transcribiendo"}
```

- `state` puede ser `En proceso`, `completado` o `error`.
- `step` indica la fase actual: `descargando`, `transcribiendo`, `resumiendo` o `extrayendo_temas`. Si `state` es `error`, indica la fase en la que falló.

Cuando `state` sea `completado`, la misma fila de `Docs` contiene `transcripcion`, `texto_bruto` y `texto_resumido`. Si es `error`, las fases anteriores ya guardadas siguen disponibles. Este endpoint procesa audios subidos a Storage; `app/main.py` conserva su flujo local anterior.

La llamada a la API puede tener coste según tu cuenta y el audio procesado.

### Acceso a llamadas con LiveKit

El endpoint genera localmente un token de LiveKit válido durante 15 minutos. El frontend debe enviar el access token de Supabase Auth; no necesita ni debe recibir `LIVEKIT_API_KEY` o `LIVEKIT_API_SECRET`.

```http
POST /reuniones/{meeting_id}/livekit-token
Authorization: Bearer <access_token_de_supabase>
```

La respuesta contiene los dos valores necesarios para conectar el cliente de LiveKit:

```json
{"serverUrl": "wss://livekit.midominio.com", "token": "<livekit_jwt>"}
```

`meeting_id` corresponde a `Docs.id`. El usuario debe ser propietario del documento o miembro de su workspace. Debe existir una fila en `calls` con ese `doc_id`, un `room_name` y una fecha `expires_at` posterior al momento de la solicitud. El nombre visible se obtiene de `profiles.username`, con el correo como alternativa. El token solo permite unirse a esa sala, publicar y suscribirse.

El endpoint devuelve `401` si el access token es inválido, `403` si el usuario no tiene acceso, `404` si la reunión no existe, `409` si la llamada no está configurada o ha caducado y `503` si falta configuración de LiveKit.

### Grabar una llamada con LiveKit Egress

La grabación usa la sala y las mismas comprobaciones de acceso del token de LiveKit. Egress genera **solo audio MP3** y lo sube directamente al bucket `meeting-audios`; no se crea otro bucket ni otro flujo de procesamiento.

```http
POST /reuniones/{meeting_id}/grabacion/iniciar
Authorization: Bearer <access_token_de_supabase>
```

El backend reserva la grabación, arranca la EC2 de Egress si está parada y solicita un RoomComposite de solo audio. Responde `202` con `recording_id`, `egress_id` y `status`. Solo se permite una grabación sin finalizar por reunión.

Para detenerla:

```http
POST /reuniones/{meeting_id}/grabacion/detener
Authorization: Bearer <access_token_de_supabase>
```

La respuesta `202` con estado `ending` no significa que el archivo ya esté subido. El frontend debe consultar:

```http
GET /reuniones/{meeting_id}/grabacion/estado
Authorization: Bearer <access_token_de_supabase>
```

Los estados son `idle`, `starting`, `active`, `ending`, `complete` y `failed`. La consulta también reconcilia las grabaciones sin finalizar con `ListEgress` para recuperar un webhook terminal que se haya perdido. Cuando el estado sea `complete`, la respuesta incluirá `audio_path` y esa misma ruta ya estará guardada en `Docs.audio_path`. Entonces se llama al endpoint existente `POST /reuniones/{meeting_id}/procesar` y se consulta `/reuniones/{meeting_id}/estado` como con cualquier audio subido manualmente.

El webhook `POST /webhooks/livekit` valida la firma y el hash del cuerpo. Al recibir la finalización, guarda `Docs.audio_path`; los eventos repetidos no vuelven a actualizarla. RoomComposite también termina cuando la sala queda vacía. Tras un periodo de inactividad, el backend apaga la EC2 únicamente si no existen grabaciones propias sin finalizar ni trabajos activos en LiveKit.

**Limitación temporal:** para posponer la migración de Supabase, los estados de grabación se guardan en memoria. Esta fase requiere un solo worker de Uvicorn y no se debe reiniciar el backend durante una grabación. La persistencia en la base de datos se añadirá en la fase siguiente antes de producción.

### Preguntar sobre una reunión

Cuando la transcripción esté lista, envía una pregunta como JSON. El endpoint usa `texto_bruto` como contexto y no guarda la pregunta ni la respuesta en nuestra base de datos:

```http
POST /reuniones/{meeting_id}/preguntar
X-API-Key: una_clave_larga_aleatoria
Content-Type: application/json

{"pregunta": "¿Qué tareas se acordaron y quién es responsable?"}
```

La respuesta tiene el formato `{"id": 123, "pregunta": "...", "respuesta": "..."}`. Devuelve `404` si la reunión no existe, `409` si aún no hay transcripción y `422` si la pregunta está vacía o supera los 2000 caracteres. Se puede configurar el modelo con `OPENAI_QA_MODEL`; por defecto usa `OPENAI_SUMMARY_MODEL` y, como último recurso, `gpt-6-luna`. Cada consulta envía la transcripción a OpenAI y puede generar coste. Para transcripciones muy largas o muchas preguntas, convendría añadir búsqueda por fragmentos (RAG) en lugar de enviar todo el texto en cada solicitud.

### Temas recurrentes

Al procesar una reunión que tenga `workspace_id`, el backend extrae sus temas, reutiliza los nombres ya existentes en ese workspace y guarda la relación en `doc_themes`. Para obtener los temas que aparecen en al menos dos reuniones:

```http
GET /workspaces/{workspace_id}/temas-recurrentes
X-API-Key: una_clave_larga_aleatoria
```

## Estructura

```text
.
├── app/
│   ├── api.py              # Endpoints HTTP
│   ├── auth.py             # Autenticación con Supabase Auth
│   ├── consultas.py        # Preguntas sobre transcripciones
│   ├── database.py         # Conexión a Supabase
│   ├── egress_ec2.py       # Arranque y apagado de la EC2 de Egress
│   ├── livekit_egress.py   # Grabaciones MP3 y validación de webhooks
│   ├── livekit_tokens.py   # Autorización y tokens de LiveKit
│   ├── recording_api.py    # Endpoints de grabación y webhook
│   ├── recording_config.py # Configuración de Egress, AWS y Supabase S3
│   ├── recording_service.py # Coordinación del ciclo de grabación
│   ├── main.py             # Ejecución por línea de comandos
│   ├── procesador.py       # Descarga, transcripción, resumen y actualización
│   ├── temas.py            # Extracción y consulta de temas por workspace
│   ├── transcriptor.py     # Flujo anterior con audio local (legacy)
│   ├── unificador.py       # Flujo anterior (legacy)
│   └── resume.py           # Flujo anterior (legacy)
├── .env.example            # Plantilla de configuración sin secretos
├── .env                    # Credenciales locales; no debe subirse
└── README.md
```

## Estado del proyecto

El procesamiento corre en segundo plano dentro del proceso de la API. Si el servidor se reinicia mientras una reunión está `En proceso`, al arrancar se marca como `error` y puede volver a procesarse. Con varios workers o instancias, la marca de arranque debería ejecutarse una sola vez. No incluyas una clave secreta en código frontend desplegado públicamente; para producción, protege este endpoint mediante autenticación de usuario o un servicio backend de confianza.

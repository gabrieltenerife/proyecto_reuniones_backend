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
python -m pip install openai python-dotenv supabase fastapi uvicorn livekit-api
```

## Configuración

1. Crea un archivo `.env` en la raíz del proyecto.
2. Añade tu clave:

    ```dotenv
    OPENAI_API_KEY=tu_clave_de_api
    SUPABASE_URL=https://vxagataaejcqsrojdniw.supabase.co
    SUPABASE_SECRET_KEY=tu_clave_secreta_nueva
    SUPABASE_STORAGE_BUCKET=meeting-audios
    OPENAI_SUMMARY_MODEL=gpt-6-luna
    LIVEKIT_URL=wss://livekit.midominio.com
    LIVEKIT_API_KEY=tu_api_key_de_livekit
    LIVEKIT_API_SECRET=tu_api_secret_de_livekit
    # Opcional: orígenes web permitidos, separados por comas.
    CORS_ORIGINS=https://tu-frontend.example
    ```

No compartas ni subas `.env` al repositorio. La clave secreta de Supabase y la clave de OpenAI solo deben usarse en este backend. El audio se envía a OpenAI para su transcripción.

## Uso

Arranca la API desde la raíz del proyecto:

```powershell
python -m uvicorn app.api:app --host 0.0.0.0 --port 8000
```

Todos los endpoints, salvo `/health` y los de invitados, exigen el access token de Supabase Auth del usuario. Devuelven `401` si falta o no es válido y `403` si el usuario no tiene acceso a esa reunión o workspace.

Después de subir el audio y guardar `audio_path`, el frontend solicita el procesamiento. La API responde `202` de inmediato y procesa la reunión en segundo plano:

```js
const apiBase = API_URL.replace(/\/+$/, "");
const headers = { Authorization: `Bearer ${accessToken}`, "ngrok-skip-browser-warning": "1" };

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
Authorization: Bearer <access_token_de_supabase>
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

### Invitados sin cuenta

El enlace de invitación lleva `calls.code`. Estos endpoints no piden sesión, limitan las peticiones por IP y solo dan acceso a esa llamada:

| Endpoint | Uso |
| --- | --- |
| `GET /invitados/{codigo}` | Título, organizador y si se graba |
| `POST /invitados/{codigo}/solicitudes` | Pide entrar: `{"nombre": "...", "acepta_grabacion": true}`. Devuelve `solicitud_id` y `secreto` |
| `POST /invitados/{codigo}/solicitudes/{id}/estado` | Con `{"secreto": "..."}`, dice si está `esperando`, `admitido` (con `url` y `token`), `rechazado` o `terminada` |

Para quien organiza, con su access token:

| Endpoint | Uso |
| --- | --- |
| `GET /reuniones/{id}/sala-espera` | Quién espera |
| `POST /reuniones/{id}/solicitudes/{solicitud}/admitir` | Deja entrar |
| `POST /reuniones/{id}/solicitudes/{solicitud}/rechazar` | No deja entrar |
| `POST /reuniones/{id}/cerrar-sala` | Desconecta a todos al terminar |

El límite por IP se guarda en memoria. Detrás de un proxy en otra máquina, arranca uvicorn con `--forwarded-allow-ips` y la IP del proxy; si no, todos los invitados comparten el mismo límite.

### Preguntar sobre una reunión

Cuando la transcripción esté lista, envía una pregunta como JSON. El endpoint usa `texto_bruto` como contexto y no guarda la pregunta ni la respuesta en nuestra base de datos:

```http
POST /reuniones/{meeting_id}/preguntar
Authorization: Bearer <access_token_de_supabase>
Content-Type: application/json

{"pregunta": "¿Qué tareas se acordaron y quién es responsable?"}
```

La respuesta tiene el formato `{"id": 123, "pregunta": "...", "respuesta": "..."}`. Devuelve `404` si la reunión no existe, `409` si aún no hay transcripción y `422` si la pregunta está vacía o supera los 2000 caracteres. Se puede configurar el modelo con `OPENAI_QA_MODEL`; por defecto usa `OPENAI_SUMMARY_MODEL` y, como último recurso, `gpt-6-luna`. Cada consulta envía la transcripción a OpenAI y puede generar coste. Para transcripciones muy largas o muchas preguntas, convendría añadir búsqueda por fragmentos (RAG) en lugar de enviar todo el texto en cada solicitud.

### Temas recurrentes

Al procesar una reunión que tenga `workspace_id`, el backend extrae sus temas, reutiliza los nombres ya existentes en ese workspace y guarda la relación en `doc_themes`. Para obtener los temas que aparecen en al menos dos reuniones:

```http
GET /workspaces/{workspace_id}/temas-recurrentes
Authorization: Bearer <access_token_de_supabase>
```

## Estructura

```text
.
├── app/
│   ├── acceso.py           # Permisos sobre reuniones y workspaces
│   ├── api.py              # Endpoints HTTP
│   ├── auth.py             # Autenticación con Supabase Auth
│   ├── consultas.py        # Preguntas sobre transcripciones
│   ├── database.py         # Conexión a Supabase
│   ├── invitados.py        # Entrada de invitados y sala de espera
│   ├── livekit_tokens.py   # Autorización y tokens de LiveKit
│   ├── main.py             # Ejecución por línea de comandos
│   ├── procesador.py       # Descarga, transcripción, resumen y actualización
│   ├── temas.py            # Extracción y consulta de temas por workspace
│   ├── transcriptor.py     # Flujo anterior con audio local (legacy)
│   ├── unificador.py       # Flujo anterior (legacy)
│   └── resume.py           # Flujo anterior (legacy)
├── .env                    # Clave de API; no debe subirse
└── README.md
```

## Estado del proyecto

El procesamiento corre en segundo plano dentro del proceso de la API. Si el servidor se reinicia mientras una reunión está `En proceso`, al arrancar se marca como `error` y puede volver a procesarse. Con varios workers o instancias, la marca de arranque debería ejecutarse una sola vez.

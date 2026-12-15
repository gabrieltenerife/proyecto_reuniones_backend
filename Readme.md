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
- Un proyecto de Supabase con una tabla `Docs` y las columnas `id`, `audio_path`, `texto_bruto`, `texto_resumido` y `transcripcion`.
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
python -m pip install openai python-dotenv supabase fastapi uvicorn
```

## Configuración

1. Crea un archivo `.env` en la raíz del proyecto.
2. Añade tu clave:

    ```dotenv
    OPENAI_API_KEY=tu_clave_de_api
    SUPABASE_URL=https://vxagataaejcqsrojdniw.supabase.co
    SUPABASE_SECRET_KEY=tu_clave_secreta_nueva
    REUNIONES_API_KEY=una_clave_larga_aleatoria
    SUPABASE_STORAGE_BUCKET=meeting-audios
    OPENAI_SUMMARY_MODEL=gpt-6-luna
    # Opcional: orígenes web permitidos, separados por comas.
    CORS_ORIGINS=https://tu-frontend.example
    ```

No compartas ni subas `.env` al repositorio. La clave secreta de Supabase y la clave de OpenAI solo deben usarse en este backend. El audio se envía a OpenAI para su transcripción.

## Uso

Arranca la API desde la raíz del proyecto:

```powershell
python -m uvicorn app.api:app --host 0.0.0.0 --port 8000
```

Después de subir el audio y guardar `audio_path`, el frontend debe solicitar el procesamiento:

```js
const apiBase = API_URL.replace(/\/+$/, "");
const respuesta = await fetch(`${apiBase}/reuniones/${meetingId}/procesar`, {
  method: "POST",
  headers: {
    "X-API-Key": API_KEY,
    "ngrok-skip-browser-warning": "1",
  },
});

if (!respuesta.ok) {
  throw new Error(await respuesta.text());
}
```

Al terminar, la misma fila de `Docs` contiene `transcripcion`, `texto_bruto` y `texto_resumido`. Este endpoint procesa audios subidos a Storage; `app/main.py` conserva su flujo local anterior.

La llamada a la API puede tener coste según tu cuenta y el audio procesado.

### Preguntar sobre una reunión

Cuando la transcripción esté lista, envía una pregunta como JSON. El endpoint usa `texto_bruto` como contexto y no guarda la pregunta ni la respuesta en nuestra base de datos:

```http
POST /reuniones/{meeting_id}/preguntar
X-API-Key: una_clave_larga_aleatoria
Content-Type: application/json

{"pregunta": "¿Qué tareas se acordaron y quién es responsable?"}
```

La respuesta tiene el formato `{"id": 123, "pregunta": "...", "respuesta": "..."}`. Devuelve `404` si la reunión no existe, `409` si aún no hay transcripción y `422` si la pregunta está vacía o supera los 2000 caracteres. Se puede configurar el modelo con `OPENAI_QA_MODEL`; por defecto usa `OPENAI_SUMMARY_MODEL` y, como último recurso, `gpt-6-luna`. Cada consulta envía la transcripción a OpenAI y puede generar coste. Para transcripciones muy largas o muchas preguntas, convendría añadir búsqueda por fragmentos (RAG) en lugar de enviar todo el texto en cada solicitud.

## Llamadas en vivo y grabación

`app/llamadas.py` implementa las rutas `/llamadas`, `/invitados` y `/livekit/webhook` que usa el frontend (contrato en su `docs/llamadas-api.md`). La grabación la hace LiveKit Egress en el servidor.

```powershell
docker compose -f infra/docker-compose.yml up -d      # LiveKit (7890-7892), Redis y Egress
python -m uvicorn app.api:app --host 0.0.0.0 --port 8000   # 0.0.0.0: LiveKit avisa por webhook
```

Necesita en el `.env` `SUPABASE_SECRET_KEY` y las variables `LIVEKIT_*` de `.env.example`. En el frontend, `VITE_BACKEND_URL=http://127.0.0.1:8000` y sin `VITE_LIVEKIT_URL`.

- Egress escribe en `grabaciones/<id de la reunión>/`. Al terminar la llamada, el backend junta los tramos (pausar y volver a grabar crea uno nuevo), sube el audio a `meeting-audios` y el vídeo a `meeting-videos`, y transcribe con `process_meeting`. Los archivos locales no se borran.
- Si la subida del vídeo falla (límite de 50 MB de Supabase gratuito), el archivo queda en la carpeta y la reunión se guarda igualmente con el audio.
- Los puertos 7890-7892 evitan chocar con otro LiveKit en el 7880. Las claves de `infra/` son solo de desarrollo.
- El vídeo se compone sin Chrome (`enable_template_sdk`): sale una cuadrícula sin nombres.
- Las llamadas se guardan en `calls`; `participants` y `externals` se llevan en memoria, así que reiniciar el backend en mitad de una llamada los reinicia.

## Estructura

```text
.
├── app/
│   ├── api.py              # Endpoints HTTP
│   ├── consultas.py        # Preguntas sobre transcripciones
│   ├── database.py         # Conexión a Supabase
│   ├── main.py             # Ejecución por línea de comandos
│   ├── procesador.py       # Descarga, transcripción, resumen y actualización
│   ├── transcriptor.py     # Flujo anterior con audio local (legacy)
│   ├── unificador.py       # Flujo anterior (legacy)
│   └── resume.py           # Flujo anterior (legacy)
├── .env                    # Clave de API; no debe subirse
└── README.md
```

## Estado del proyecto

La API procesa la reunión de forma síncrona; el cliente debe esperar su respuesta antes de asumir que la transcripción y el resumen están listos. No incluyas una clave secreta en código frontend desplegado públicamente; para producción, protege este endpoint mediante autenticación de usuario o un servicio backend de confianza.

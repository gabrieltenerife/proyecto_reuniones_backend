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
python -m pip install -r requirements.txt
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

### Grabación de llamadas LiveKit

La grabación crea **un único OGG de audio mezclado**, sin vídeo, mediante LiveKit Egress. Egress sube directamente el archivo al bucket privado; FastAPI solo guarda referencias y metadata. Se utiliza `calls.doc_id = Docs.id`, sin crear otra tabla de llamadas. El usuario debe ser propietario del documento o miembro de su workspace, como para `livekit-token`.

**Antes de desplegar:**

1. Revisa y aplica `migrations/001_call_recordings.sql` en el SQL Editor del proyecto Supabase correcto. La migración crea `call_recordings`, `livekit_webhook_events`, `egress_instance_state` y funciones RPC; el acceso directo queda reservado a `service_role`. No se ejecuta automáticamente al arrancar el backend.
2. Crea en Storage el bucket **privado** `call-recordings` y permite `audio/ogg` y tamaños acordes a la duración. En Storage → S3 Configuration genera las credenciales S3 de Supabase; copia el endpoint y la región. Estas claves dan acceso amplio al Storage y eluden RLS: mantenlas exclusivamente en el backend. `SUPABASE_S3_REGION` es la región de Supabase y no tiene por qué coincidir con `AWS_REGION`.
3. Copia las variables nuevas de `.env.example` al entorno del backend. Conserva las existentes `LIVEKIT_URL`, `LIVEKIT_API_KEY` y `LIVEKIT_API_SECRET`. `LIVEKIT_WEBHOOK_PUBLIC_URL` debe ser la URL HTTPS **completa**, terminada en `/webhooks/livekit`, accesible desde LiveKit. Se envía como webhook específico de la petición; no requiere cambiar automáticamente la configuración global del servidor.
4. El backend necesita conectividad privada hacia la EC2 Egress y HTTPS a LiveKit y Supabase. Antes de realizar este cambio de infraestructura, comprueba la versión real del contenedor y acuerda una ventana de mantenimiento: añade `health_port: 8080` a `/opt/egress/config.yaml` y reinicia el servicio Egress según tu procedimiento. Con `network_mode: host` no añadas `ports:`. En el Security Group permite TCP 8080 **solo** desde el SG o red privada del backend, nunca desde Internet. Usa `EGRESS_HEALTH_URL=http://172.31.4.39:8080/` si la IP privada sigue siendo esa. No expongas Redis ni abras el puerto de health públicamente.
5. Concede al rol IAM del backend `ec2:DescribeInstances` y `ec2:DescribeInstanceStatus` en `Resource: "*"`; concede `ec2:StartInstances` únicamente sobre el ARN de la EC2 indicada. Para habilitar el apagado más adelante, añade `ec2:StopInstances` sobre ese mismo ARN. Boto3 utiliza su cadena habitual de credenciales; en producción usa IAM Role. No son las credenciales S3 de Supabase.
6. Instala `requirements.txt` y arranca `uvicorn` como se indica arriba. Mantén al menos una instancia FastAPI en ejecución: su supervisor reanuda las tareas persistidas tras un reinicio. Asegura que los timeouts del proxy HTTP sean mayores que `EGRESS_START_TIMEOUT_SECONDS + 45`; el arranque en frío puede tardar minutos.

Ejemplo de política IAM para el rol del backend; sustituye cuenta e ID de instancia. Omite `StopInstances` durante la fase inicial si no quieres conceder aún ese permiso:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": ["ec2:DescribeInstances", "ec2:DescribeInstanceStatus"], "Resource": "*"},
    {"Effect": "Allow", "Action": ["ec2:StartInstances", "ec2:StopInstances"], "Resource": "arn:aws:ec2:eu-west-1:<cuenta>:instance/<id-instancia>"}
  ]
}
```

La verificación de salud comprueba EC2, sus status checks y el JSON de Egress (`NodeId`, `CpuLoad`). Eso **no demuestra por sí solo** que el trabajador esté registrado o tenga capacidad: la confirmación definitiva es la aceptación de `StartEgress` y posteriormente el estado `active`. Si el registro aún no está disponible o hay un timeout ambiguo, el trabajo queda pendiente de reconciliación, no se relanza ciegamente.

Para identificar las versiones sin actualizar imágenes, en la EC2 LiveKit ejecuta `cd /opt/livekit`, `sudo docker compose ps` y `sudo docker compose logs <servicio-livekit> | grep 'starting LiveKit server'`. En la EC2 Egress, cuando esté encendida, ejecuta `sudo docker exec livekit-egress egress --version`. La sonda realizada al servidor configurado confirmó que existe `StartEgress`; no se pudo verificar la versión literal ni la imagen Egress apagada.

#### Uso desde el frontend

En todos los endpoints siguientes, `meeting_id` es `Docs.id` y se usa `Authorization: Bearer <token Supabase>`:

```http
POST /reuniones/{meeting_id}/grabacion/iniciar
Authorization: Bearer <token>
```

La sala LiveKit debe estar activa. El servidor reserva la grabación de manera idempotente, arranca/reutiliza la EC2 y responde `202` con `id`, `egress_id` y `status` cuando LiveKit haya aceptado. `starting` todavía no significa que se esté grabando: espera a `active`. Si expira el tiempo de espera devuelve `503` con `recording_id`; consulta el estado antes de reintentar. Un reintento no crea otro Egress mientras el anterior sea incierto.

```http
GET /reuniones/{meeting_id}/grabacion/estado
POST /reuniones/{meeting_id}/grabacion/detener
GET /reuniones/{meeting_id}/grabacion/url
Authorization: Bearer <token>
```

Detener devuelve `202`; `ending` significa que todavía puede estar subiendo. En `complete` se incluyen `bucket`, `object_path`, duración y tamaño; el backend ha confirmado que el objeto existe. La URL de reproducción solo se entrega tras autorizar al usuario y caduca en 60 segundos. Comprueba también el archivo en Storage → `call-recordings` → `recordings/{meeting_id}/`. Los estados `failed` y `cancelled` son terminales; los detalles sanitizados quedan en `call_recordings` para el operador. El webhook `/webhooks/livekit` verifica JWT y hash con el SDK oficial y guarda los IDs de eventos sin almacenar su cuerpo o secretos.

#### Apagado y recuperación

`EGRESS_AUTO_STOP_ENABLED=false` es el valor inicial recomendado y debe ser igual en todos los workers. La reserva SQL, los leases, el bloqueo de apagado y la deduplicación son compartidos entre workers. Cuando se habilita, solo se intenta apagar después del periodo `EGRESS_AUTO_STOP_DELAY_SECONDS`, de comprobar que no hay reservas activas o inciertas y de consultar los Egress activos en LiveKit. Un inicio concurrente cancela el apagado pendiente o espera a que termine. El control automático presupone que **todos los inicios y paradas de esta EC2 pasan por este coordinador**; una operación externa concurrente podría invalidar la comprobación.

Ante un `StartEgress` con resultado ambiguo, se busca por sala y ruta única; si no puede probarse el resultado, la grabación queda en `submitting` y bloquea el apagado y nuevos intentos de esa llamada. Ante un `StopInstances` ambiguo, la barrera `issued` bloquea nuevos arranques hasta observar la EC2 en `stopped`. En cualquiera de esos casos consulta logs, LiveKit, Storage y AWS antes de intervenir: no elimines reservas ni fuerces la liberación de una barrera sin confirmar que no existen trabajos o peticiones pendientes. Esta estrategia prioriza la seguridad y puede requerir intervención manual si una respuesta o un webhook se pierden definitivamente.

La concurrencia lógica no garantiza capacidad física: la EC2 de 2 vCPU puede rechazar o degradar dos grabaciones simultáneas. No se cambia su tipo ni el `cpu_cost` automáticamente. El servidor configurado respondió a una sonda de `StartEgress`, pero la versión exacta de la imagen Egress instalada y el formato real deben verificarse con la prueba real. `livekit/egress:latest` puede cambiar al actualizar la imagen: registra su versión/digest y vuelve a probar antes de cualquier actualización.

La salida no actualiza `Docs.audio_path` ni inicia transcripción automáticamente: el procesador existente lee del bucket `meeting-audios`, no de `call-recordings`. Tampoco modifica `calls.recording` o `Docs.state`, que tienen otros usos.

La coordinación de grabaciones soporta varios workers, pero el procesamiento de transcripciones anterior todavía no: su recuperación de `En proceso` se ejecuta al arrancar cada worker. Además, en la inspección el esquema Supabase publicado no exponía `Docs.step`, aunque el procesador lo utiliza. Revisa ambos puntos independientemente antes de escalar ese flujo.

#### Pruebas

```powershell
python -m pip install -r requirements-dev.txt
python -m pytest -q
```

La prueba real inicia grabaciones facturables, espera y las detiene; no elimina archivos ni apaga EC2. Antes de ejecutarla aplica la migración, crea el bucket, configura el backend y `health_port`, deja `EGRESS_AUTO_STOP_ENABLED=false` y conecta participantes con micrófono en **dos salas diferentes**. Las dos reuniones deben ser accesibles para el token Supabase utilizado. Ejemplo PowerShell (no subas estos valores al repositorio):

```powershell
$env:EGRESS_REAL_CONFIRM = 'YES'
$env:EGRESS_REAL_API_URL = 'https://<backend>'
$env:EGRESS_REAL_USER_TOKEN = '<token Supabase>'
$env:EGRESS_REAL_MEETING_A = '<id reunión A>'
$env:EGRESS_REAL_MEETING_B = '<id reunión B>'
$env:EGRESS_REAL_SAVE_DIR = '<directorio local privado para escuchar>'
python tests/integracion_real.py
```

La prueba también necesita `AWS_REGION`, `EGRESS_EC2_INSTANCE_ID`, `SUPABASE_URL` y `SUPABASE_SECRET_KEY` en el entorno o `.env`; necesita permisos AWS `DescribeInstances`. Verifica inicio duplicado idempotente, dos grabaciones, EC2 encendida mientras B sigue activa, subida, duración y webhook real. Si se indica `EGRESS_REAL_SAVE_DIR`, descarga los audios para escucha manual; si existe `ffprobe`, comprueba que hay audio y no vídeo. **Escucha ambos archivos y verifica todas las voces**: los metadatos por sí solos no lo prueban. El script intenta detener ambas grabaciones incluso si falla; comprueba manualmente las reservas y EC2 después. Prueba arranque fallido, reinicio de backend y apagado real solo en un entorno de pruebas y con autorización operativa.

Una vez probada la fase inicial, para comprobar también el apagado habilita explícitamente `EGRESS_AUTO_STOP_ENABLED=true` en el backend y ejecuta otra vez la prueba con `$env:EGRESS_REAL_EXPECT_AUTO_STOP='YES'`. El script esperará hasta 480 segundos a que EC2 esté detenida; ajusta opcionalmente `EGRESS_REAL_WAIT_STOP_SECONDS` si el periodo de seguridad es mayor. No uses esta opción con trabajos externos o usuarios reales.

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

El procesamiento corre en segundo plano dentro del proceso de la API. Si el servidor se reinicia mientras una reunión está `En proceso`, al arrancar se marca como `error` y puede volver a procesarse. Con varios workers o instancias, la marca de arranque debería ejecutarse una sola vez. No incluyas una clave secreta en código frontend desplegado públicamente; para producción, protege este endpoint mediante autenticación de usuario o un servicio backend de confianza.

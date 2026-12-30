# Temp Music (`sebasa-tempmusic`) — puerto 7893

Pegás un link y la app corre la herramienta que corresponde con tu configuración:

| Link | Herramienta |
|------|-------------|
| beatport.com / beatsource.com | [beatportdl](https://github.com/unspok3n/beatportdl) |
| tidal.com | [tidaler](https://pypi.org/project/tidaler/) (fork mantenido de tidal-dl-ng; el paquete original ya no está en PyPI) |
| open.spotify.com / spotify.link | [spotDL](https://github.com/spotDL/spotify-downloader) |
| soundcloud.com / snd.sc | [scdl](https://github.com/scdl-org/scdl) |
| *.bandcamp.com | compras vía [bandcampsync](https://github.com/meeb/bandcampsync), lo demás yt-dlp |
| todo lo demás | yt-dlp |

Cada descarga queda en su carpeta y se **borra sola a las 24 h** (revisión cada 5 min). Se baja archivo por archivo o todo junto en `.zip` (el nombre del zip es automático: álbum, playlist o tema). El botón **Historial** (arriba a la derecha) guarda un registro persistente de todo lo descargado —sobrevive al borrado de 24 h— con un botón para volver a bajar cada cosa. El historial vive en `data/history.jsonl`.

## Buscador

Arriba hay un toggle **Pegar link / Buscar**. En modo *Buscar* escribís el nombre de un tema (o artista/álbum) y la app consulta en paralelo:

| Fuente | Cómo |
|--------|------|
| Spotify | API de búsqueda de spotDL (credenciales incluidas) |
| Tidal | `tidalapi` (viene con tidaler), con tu sesión iniciada |
| Beatport | API v4, reusando el token OAuth que guarda beatportdl |
| YouTube | `yt-dlp` (`ytsearch`), sin credenciales |
| Soulseek | daemon [soulseek-rs](https://github.com/michel/soulseek-rs) por JSON-RPC (socket Unix) |

Los resultados salen agrupados por plataforma, cada uno con un botón de descarga que crea el trabajo con la herramienta que corresponde (misma maquinaria que pegar el link). Las fuentes que no estén configuradas/logueadas avisan junto a su grupo y no frenan a las demás.

### Soulseek

Red P2P: en **Ajustes → Soulseek** cargás tu **usuario y clave** (se guardan sólo en el nodo, `config/soulseek.json`, permisos 600). La app corre el daemon `soulseek-rs` dentro del contenedor y le habla por un socket Unix. Las descargas dependen de que el otro usuario esté online y con slots libres, y la búsqueda tarda unos segundos en juntar respuestas de la red. Los archivos bajan a `data/slsk/incoming` y se mueven a la carpeta del trabajo al terminar.

## Dónde se editan las credenciales

Todo desde la propia app → **Ajustes**:

- **Beatport:** primer cuadro, `username:` y `password:` (archivo `beatportdl-config.yml`). Una vez guardada, la contraseña no vuelve a mostrarse (aparece como `********`; si la dejás así se conserva la guardada).
- **Tidal:** botón **Iniciar sesión en Tidal** → abrís el link, iniciás sesión, y pegás la URL de la página «Oops» donde terminás. El token queda guardado; no hay usuario/clave que guardar. Calidad y plantillas de nombre están en el cuadro *Opciones de Tidal* (`quality_audio`: `LOW`, `HIGH`, `LOSSLESS`, `HI_RES_LOSSLESS`).
- **yt-dlp:** cuadro `yt-dlp.conf`, una opción por línea.
- **spotDL:** cuadro de argumentos (`spotdl.args`). Por defecto toma el audio de YouTube Music en Opus sin recodificar (~160 kbps, lo máximo que da YouTube gratis). Con cookies de YouTube Music Premium (`--cookie-file`) y `--format m4a` se llega a AAC 256 kbps. `--output` lo pone la app.
- **SoundCloud:** cuadro `scdl.cfg`. Baja el archivo original si el artista lo habilitó; si no, el mejor stream (FLAC cuando hay lossless). Con `auth_token` de una cuenta Go+ obtiene los streams de 256 kbps. El token se guarda y se muestra enmascarado.
- **Bandcamp:** formato (FLAC por defecto) y cookies de tu sesión (formato Netscape `cookies.txt` o el header `Cookie`). Con cookies, si el link es de algo que compraste, baja el archivo de descarga oficial en ese formato; si no lo compraste o no hay cookies, usa yt-dlp (stream público, MP3 128 kbps). Las cookies nunca se devuelven por la API.

- **Soulseek:** usuario y clave de tu cuenta (se guardan en `config/soulseek.json`, permisos 600; la clave no se vuelve a mostrar). Ver la sección *Buscador → Soulseek*.

En disco viven en `${APP_DATA_DIR}/data/app/config/` dentro del Umbrel (`beatportdl-config.yml`, `yt-dlp.conf`, `tidaler/settings.json`, `tidaler/token.json`, `spotdl.args`, `scdl/scdl.cfg`, `bandcamp.json`, `bandcamp-cookies.txt`, `soulseek.json`). El estado del daemon de Soulseek vive en `${APP_DATA_DIR}/data/app/slsk/`.

## Acceso y túnel de Cloudflare

La app tiene **login propio** y desactiva el login de Umbrel (`PROXY_AUTH_ADD: "false"`), para poder publicarla. La contraseña es la que Umbrel genera para la app (se ve en la tarjeta de la app); si preferís otra, definí `ACCESS_PASSWORD` en el `docker-compose.yml`. Sin contraseña la app queda bloqueada.

Para publicarla, en Cloudflare Zero Trust → Networks → Tunnels, agregá un *Public hostname* con servicio `http://<ip-de-tu-umbrel>:7893` (o `http://localhost:7893` si `cloudflared` corre en el mismo Umbrel). Recomendado: poné además una política de **Cloudflare Access** delante, porque la app guarda tus credenciales de Beatport y Tidal.

## Notas

- Las descargas de Beatport y de Tidal se hacen de a una (comparten carpeta/config); las de Soulseek también (comparten el daemon y su carpeta de entrada); yt-dlp corre hasta 2 en paralelo (`MAX_PARALLEL_JOBS`).
- Todos los descargadores se actualizan solos en cada arranque y desde Ajustes → *Actualizar descargadores*. scdl y spotDL viven en venvs propios (`/opt/scdl`, `/opt/spotdl`) porque sus dependencias chocan con las de bandcampsync.
- Bandcamp con dominio propio (no `*.bandcamp.com`) no se detecta solo: elegí *Bandcamp* en el selector. Para que matchee una compra, pegá el link del álbum o tema tal como figura en tu colección.
- Imagen propia en GHCR: el workflow *Release apps* la construye y fija el digest. La primera vez, hacé el paquete público en GitHub → Packages.

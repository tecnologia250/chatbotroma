# Envíos desde el panel: plantillas de WhatsApp

El panel (pestaña **Envíos**) manda mensajes sin pasar por la IA:

- **Mensaje a un cliente:** a cualquier número, aunque hayan pasado más de 24 h desde que escribió.
- **Difusión por barrio:** un aviso a todos los clientes verificados de los barrios que elijas, más números
  pegados a mano. Sale de a uno: hasta 200 por día (`DIFUSION_MAX_DIA`), y se pausa sola si la calidad del
  número baja.

WhatsApp solo deja escribirle primero a alguien con una **plantilla aprobada por Meta**. El texto libre (la
caja de la charla) sirve únicamente dentro de las 24 h del último mensaje del cliente. Los **estados** de
WhatsApp no se pueden publicar desde la API: Meta no lo permite para cuentas de empresa.

## Lo que hay que hacer una vez

1. **Cargar el ID de la cuenta en Render.** En el servicio `chatbotroma-bot` > Environment, agregar
   `WHATSAPP_WABA_ID`. El número está en developers.facebook.com > la app > WhatsApp > Configuración de la API
   ("Identificador de la cuenta de WhatsApp Business"), o en WhatsApp Manager > Información de la cuenta.
2. **Token permanente.** El `WHATSAPP_TOKEN` tiene que ser de un usuario del sistema (Business Settings >
   Usuarios del sistema) con los permisos `whatsapp_business_messaging` y `whatsapp_business_management`. El
   segundo hace falta para que el panel liste las plantillas. Los tokens temporales vencen en 24 h.
3. **Crear las plantillas** (abajo) y esperar la aprobación: tarda de minutos a un día.

## Cómo crear una plantilla

WhatsApp Manager > Plantillas de mensajes > Crear plantilla:

- Categoría: **Utilidad** (avisos sobre el lote que el cliente ya compró). Las de Marketing cuestan más y
  Meta las limita más.
- Nombre: en minúsculas y con guiones bajos, por ejemplo `novedades_barrio`.
- Idioma: **Español (ARG)**.
- Cuerpo: el texto, con `{{1}}`, `{{2}}`… donde van los datos. Meta pide un ejemplo de cada dato.
- Sin foto ni video en el encabezado: el panel no las puede armar.

En la difusión, los datos pueden llevar `{nombre}` y `{barrio}`, que se completan con los de cada cliente.

## Plantillas sugeridas

Siguen las mismas reglas que el bot: sin fechas ni plazos, sin culpar a nadie, y con la salida (BAJA) a mano.

**`novedades_barrio`** (Utilidad)
> Hola {{1}}, hay novedades de la obra de {{2}} en el panel de propietarios. Si querés, respondé este mensaje y
> te cuento. Si no querés recibir más avisos, respondé BAJA.

Ejemplos: `{{1}}` = Juan, `{{2}}` = CEPE. En la difusión: `{nombre}` y `{barrio}`.

**`retomar_consulta`** (Utilidad)
> Hola {{1}}, te escribimos de Grupo Roma por la consulta que nos dejaste. Respondé este mensaje y seguimos por
> acá.

Para contestarle a alguien que escribió hace más de 24 h.

**`aviso_barrio`** (Utilidad)
> Hola {{1}}, te dejamos un aviso sobre {{2}}: {{3}}. Ante cualquier duda, respondé este mensaje. Si no querés
> recibir más avisos, respondé BAJA.

Para avisos puntuales (un corte de calle, una reunión de vecinos). Meta revisa que `{{3}}` no se use para
publicidad.

## Bajas

Si un cliente responde BAJA, el bot deja de escribirle y no le llegan más difusiones ni plantillas. Si vuelve
a escribir por su cuenta, se reactiva solo.

## A quién le llega una difusión

A los clientes que se verificaron con el bot (el padrón no tiene teléfonos), agrupados por el barrio de sus
lotes, y a los números que se peguen a mano. Antes de mandar, el panel muestra la cantidad y hay que escribirla
para confirmar.

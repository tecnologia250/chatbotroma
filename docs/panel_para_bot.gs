/**
 * Datos del panel para el chatbot de WhatsApp (solo lectura).
 *
 * Así el bot dice siempre lo mismo que el panel: lo lee solo cada 15 minutos.
 * Hay que hacerlo UNA VEZ en el Apps Script de cada panel de propietarios
 * (CEPE, Orígenes, El Naranjo 1, El Naranjo 2 y Campo Madero):
 *
 * 1) Pegar este archivo completo en el proyecto (Archivo > Nuevo > Secuencia de comandos,
 *    nombre "bot").
 * 2) Configuración del proyecto (engranaje) > Propiedades del script > Agregar:
 *      CLAVE_BOT  = una clave larga inventada (la misma en todos los paneles y en Render
 *                   como PANEL_CLAVE_BOT)
 *      CODIGO_BOT = el código de lote demo de ese barrio (el que se usa para ver el panel)
 * 3) En la función doGet(e) que ya existe, agregar como PRIMERA línea:
 *      const paraBot = datosParaBot_(e); if (paraBot) return paraBot;
 * 4) Implementar > Gestionar implementaciones > (lápiz) > Versión: Nueva versión > Implementar.
 *    El link del panel NO cambia.
 *
 * Sin la clave correcta devuelve {"ok": false}: nadie más puede leer los datos por acá.
 */
function datosParaBot_(e) {
  const p = (e && e.parameter) || {};
  if (p.formato !== 'json') return null;
  const props = PropertiesService.getScriptProperties();
  const clave = props.getProperty('CLAVE_BOT');
  let datos = {ok: false};
  if (clave && p.clave === clave) {
    datos = getPanel(props.getProperty('CODIGO_BOT'));   // la misma función que usa el panel al ingresar
  }
  return ContentService.createTextOutput(typeof datos === 'string' ? datos : JSON.stringify(datos))
                       .setMimeType(ContentService.MimeType.JSON);
}

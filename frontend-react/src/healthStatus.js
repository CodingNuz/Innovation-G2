/** Human-readable backend status for the app header. */
export function healthLabel(health) {
  if (health?.status !== 'ok') return 'backend offline'
  if (!health.models_loaded) return 'models not loaded'
  return 'model ready'
}

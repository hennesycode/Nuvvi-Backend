"""Catálogos MATIAS usados por inventario (solo lectura; NUVVI nunca escribe en MATIAS desde aquí)."""
from apps.dian.matias_service import decrypt_secret, get_connection, get_records, is_token_expired, matias_request
from apps.dian.models import MatiasConnection

INVENTORY_CATALOGS = {
    "quantity_units": "/quantity-units",
    "taxes": "/taxes",
    "type_item_identifications": "/type-item-identifications",
    "reference_prices": "/reference-price",
}

# Códigos UN/ECE habituales que se habilitan automáticamente al inicializar el inventario.
DEFAULT_UNIT_CODES = ("94", "KGM", "LTR", "MTR", "GRM", "BX", "HUR", "DZN")


def fetch_inventory_catalogs(environment):
    """Prioriza los catálogos ya sincronizados por la conexión MATIAS; si no existen los consulta."""
    if environment not in dict(MatiasConnection.ENVIRONMENT_CHOICES):
        return {key: [] for key in INVENTORY_CATALOGS}
    connection = get_connection(environment)
    result = {}
    for key, endpoint in INVENTORY_CATALOGS.items():
        sync = connection.catalog_syncs.filter(endpoint=endpoint).first()
        if sync and sync.catalog_data:
            result[key] = sync.catalog_data
            continue
        if not connection.enabled or not connection.encrypted_access_token or is_token_expired(connection):
            result[key] = []
            continue
        response = matias_request(connection, endpoint, token=decrypt_secret(connection.encrypted_access_token))
        result[key] = get_records(response["data"]) if response["ok"] else []
    return result


def synced_catalogs(environment):
    """Catálogos ya sincronizados, **sin** llamadas de red a MATIAS.

    Se usa en escrituras de productos/impuestos para no bloquear la operación ni
    consumir cuota del proveedor: si el catálogo no está sincronizado se devuelve
    una lista vacía y la API conserva los datos recibidos.
    """
    if environment not in dict(MatiasConnection.ENVIRONMENT_CHOICES):
        return {key: [] for key in INVENTORY_CATALOGS}
    connection = get_connection(environment)
    result = {}
    for key, endpoint in INVENTORY_CATALOGS.items():
        sync = connection.catalog_syncs.filter(endpoint=endpoint).first()
        result[key] = sync.catalog_data if sync and sync.catalog_data else []
    return result


def unit_identity(item):
    """Extrae (id, code, name) de un registro del catálogo de unidades de medida."""
    unit_id = str(item.get("id") or item.get("value") or "")
    code = str(item.get("code") or item.get("abbreviation") or "")
    name = str(item.get("name") or item.get("description") or item.get("label") or code or unit_id)
    return unit_id, code, name


def find_unit(catalog, matias_unit_id):
    for item in catalog or []:
        if unit_identity(item)[0] == str(matias_unit_id):
            return unit_identity(item)
    return None


def identification_identity(item):
    return str(item.get("id") or item.get("value") or ""), str(item.get("name") or item.get("description") or item.get("code") or "")


def tax_identity(item):
    """Extrae (id, code, name) del catálogo `/taxes` de MATIAS.

    El catálogo oficial expone ``id``, ``code`` y ``name_taxe`` y **no** incluye la
    tarifa: la tarifa la define el payload validado de NUVVI.
    """
    tax_id = str(item.get("id") or item.get("value") or "")
    code = str(item.get("code") or item.get("tax_code") or "")
    name = str(
        item.get("name_taxe")
        or item.get("name")
        or item.get("description")
        or item.get("label")
        or code
        or tax_id
    )
    return tax_id, code, name


def find_tax(catalog, tax_id):
    for item in catalog or []:
        if tax_identity(item)[0] == str(tax_id):
            return tax_identity(item)
    return None


def find_identification(catalog, identification_id):
    for item in catalog or []:
        if identification_identity(item)[0] == str(identification_id):
            return identification_identity(item)
    return None

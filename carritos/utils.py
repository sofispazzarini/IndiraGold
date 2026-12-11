from __future__ import annotations
from datetime import timedelta
import logging
import re
from django.db import transaction
from django.db.models import Q, Sum
from .models import Carrito, CarritoItem
from users.models import Cliente
from django.utils import timezone
from productos.models import Variante

logger = logging.getLogger(__name__)

SESSION_CART_KEY = "carrito"
SESSION_CART_COLORS_KEY = "carrito_colores"
SESSION_CART_STARTED_AT_KEY = "carrito_started_at"
SESSION_CART_ITEM_KEY_SEPARATOR = "::"
CART_EXPIRATION_SECONDS = 60 * 60


def _normalize_hex(val: str | None) -> str | None:
    """Return a normalized hex color string like '#aabbcc' or None if invalid."""
    if not val:
        return None
    v = str(val).strip()
    m = re.match(r'^#?([0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$', v)
    if not m:
        return None
    return f"#{m.group(1).lower()}"


def _normalize_color_token(value) -> str:
    if value is None:
        return ""
    token = str(value).strip().lower()
    if not token:
        return ""
    token = re.sub(r"[^a-z0-9#]+", "_", token)
    return token.strip("_")


def _make_cart_item_key(variante_id, color_nombre=None, color_hex=None) -> str:
    base_key = str(int(variante_id))
    # El nombre identifica al color; varios colores pueden compartir el mismo hex
    # (ej. Marrón y Beige con #888888), así que el hex solo se usa si no hay nombre.
    color_token = _normalize_color_token(color_nombre or color_hex)
    return f"{base_key}{SESSION_CART_ITEM_KEY_SEPARATOR}{color_token}" if color_token else base_key


def _parse_cart_item_key(key) -> tuple[int | None, str]:
    raw_key = str(key or "")
    if SESSION_CART_ITEM_KEY_SEPARATOR in raw_key:
        variante_part, color_token = raw_key.split(SESSION_CART_ITEM_KEY_SEPARATOR, 1)
    else:
        variante_part, color_token = raw_key, ""

    try:
        variante_id = int(variante_part)
    except (TypeError, ValueError):
        return None, ""

    return variante_id, color_token


def _to_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None

def precio_unitario_vigente(variante):
    """Precio que se cobra hoy por una variante: el precio publicado del producto con el
    aumento y el descuento activos aplicados (Producto.calcular_precio). Es el mismo para
    invitados, clientes logueados y ventas presenciales.
    El precio del producto manda: los talles no tienen precio propio editable y su
    copia (Variante.precio) puede quedar vieja."""
    producto = variante.producto
    return producto.calcular_precio(producto.precio or variante.precio)


def refrescar_precios_carrito(carrito):
    """Actualiza el precio de cada ítem del carrito al precio vigente (aumentos y ofertas incluidos)
    antes de mostrar el checkout o cobrar."""
    if carrito is None:
        return
    for item in carrito.items.select_related('variante__producto'):
        precio = precio_unitario_vigente(item.variante)
        if item.precio_unitario != precio:
            item.precio_unitario = precio
            item.save()


def obtener_o_crear_carrito(request):
    if request.user.is_authenticated:
        carrito, _ = Carrito.objects.get_or_create(cliente=request.user)
        return carrito

    # 1. Forzar a Django a generar una clave de sesión si no existe
    if not request.session.session_key:
        request.session.save()

    session_id = request.session.session_key

    # 2. Obtener o crear el carrito asociado a la session_key fija
    carrito, _ = Carrito.objects.get_or_create(session_id=session_id)
    return carrito

def get_cart_started_at(session) -> int | None:
    return _to_int(session.get(SESSION_CART_STARTED_AT_KEY))


def set_cart_started_at_if_missing(session) -> None:
    if get_cart_started_at(session) is None:
        session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp())
        session.modified = True


def clear_cart_session(session) -> None:
    session.pop(SESSION_CART_KEY, None)
    session.pop(SESSION_CART_COLORS_KEY, None)
    session.pop(SESSION_CART_STARTED_AT_KEY, None)
    session.modified = True


def buscar_item_carrito(carrito, variante_id, color_nombre=None, color_hex=None):
    """Busca una línea existente en `carrito` para `(variante_id, color)` normalizando nombre/hex
    para evitar duplicados por diferencias de mayúsculas o `color_hex=None`."""
    nombre_limpio = (color_nombre or '').strip() or None
    hex_limpio = _normalize_hex(color_hex)
    qs = carrito.items.filter(variante_id=variante_id)
    if nombre_limpio:
        item = qs.filter(color_nombre__iexact=nombre_limpio).order_by('id').first()
        if item is not None:
            return item
        token = _normalize_color_token(nombre_limpio)
        for candidato in qs.order_by('id'):
            if _normalize_color_token(candidato.color_nombre) == token:
                return candidato
        return None
    qs_sin_nombre = qs.filter(Q(color_nombre__isnull=True) | Q(color_nombre=''))
    if hex_limpio:
        item = qs_sin_nombre.filter(color_hex__iexact=hex_limpio).order_by('id').first()
        if item is not None:
            return item
    return qs_sin_nombre.filter(Q(color_hex__isnull=True) | Q(color_hex='')).order_by('id').first()


def cantidad_variante_en_carrito_bd(carrito, variante_id, color_nombre=None, excluir_item_id=None):
    """Cantidad ya presente en `carrito` (BD) para esa variante (o para ese color si se indica)."""
    qs = carrito.items.filter(variante_id=variante_id)
    if excluir_item_id is not None:
        qs = qs.exclude(pk=excluir_item_id)
    nombre_limpio = (color_nombre or '').strip() or None
    if nombre_limpio is not None:
        qs = qs.filter(color_nombre__iexact=nombre_limpio)
    return qs.aggregate(total=Sum('cantidad'))['total'] or 0


def sincronizar_sesion_carrito(session, carrito) -> None:
    """Refleja los ítems persistidos de un carrito autenticado en la sesión y limpia el timer
    de invitado (para autenticados manda Carrito.expires_at en BD)."""
    if carrito is None:
        clear_cart_session(session)
        return
    carrito_final = {}
    colores_final = {}
    for item_db in carrito.items.select_related('variante').order_by('id'):
        color_nombre = (item_db.color_nombre or '').strip() or None
        color_hex = _normalize_hex(item_db.color_hex)
        item_key = _make_cart_item_key(item_db.variante_id, color_nombre, color_hex)
        carrito_final[item_key] = carrito_final.get(item_key, 0) + item_db.cantidad
        if item_key not in colores_final or (color_hex and not colores_final[item_key].get("hex")):
            colores_final[item_key] = {
                "nombre": color_nombre,
                "hex": color_hex,
            }
    if not carrito_final:
        clear_cart_session(session)
        return
    session[SESSION_CART_KEY] = carrito_final
    session[SESSION_CART_COLORS_KEY] = colores_final
    session.pop(SESSION_CART_STARTED_AT_KEY, None)
    session.modified = True


def get_cart_seconds_left(session, carrito_db=None) -> int:
    """
    Calcula segundos restantes del carrito.
    Si hay un carrito de BD, usa su expires_at.
    Si no, usa la sesión.
    Retorna 0 si el carrito está vacío.
    """
    # Si hay carrito en BD, usar su expires_at
    if carrito_db is not None:
        # Si el carrito está vacío, no hay tiempo restante
        if not hasattr(carrito_db, 'items') or carrito_db.items.count() == 0:
            return 0
        if hasattr(carrito_db, 'expires_at') and carrito_db.expires_at:
            now = timezone.now()
            if carrito_db.expires_at > now:
                return int((carrito_db.expires_at - now).total_seconds())
            return 0

    # Fallback a sesión para usuarios no logueados
    cart = session.get(SESSION_CART_KEY)
    if not isinstance(cart, dict) or not cart:
        return 0

    # Verificar que haya items con cantidad > 0
    total_items = sum(int(v) for v in cart.values() if isinstance(v, (int, str)) and str(v).isdigit())
    if total_items == 0:
        return 0

    started_at = get_cart_started_at(session)
    if started_at is None:
        set_cart_started_at_if_missing(session)
        return CART_EXPIRATION_SECONDS

    elapsed = int(timezone.now().timestamp()) - started_at
    return max(0, CART_EXPIRATION_SECONDS - elapsed)


def expire_cart_if_needed(session) -> bool:
    cart = session.get(SESSION_CART_KEY)
    if not isinstance(cart, dict) or not cart:
        clear_cart_session(session)
        return False

    if get_cart_seconds_left(session) <= 0:
        clear_cart_session(session)
        return True

    return False


def vaciar_carrito_si_vencio(request, carrito):
    """El carrito de un cliente logueado vence igual que el de un invitado (1 hora desde que
    agregó el primer producto): si venció, se vacía en la base y se avisa una sola vez."""
    if carrito is None or not carrito.expires_at or carrito.expires_at > timezone.now():
        return False
    if not carrito.items.exists():
        return False
    carrito.items.all().delete()
    clear_cart_session(request.session)
    from django.contrib import messages
    messages.info(request, "Tu carrito expiró luego de 1 hora y los productos fueron eliminados.")
    return True


def get_or_create_cart(request, vaciar_vencido=True):
    """
    Busca el carrito actual del usuario (ya sea logueado o anónimo).
    Retorna None para administradores.
    Si `vaciar_vencido=False`, devuelve el carrito sin ejecutar la limpieza automática
    de vencimiento (útil cuando el llamador necesita inspeccionar si venció para cortar el flujo).
    """

    # USUARIO LOGUEADO
    if request.user.is_authenticated:
        # Los administradores no tienen carrito
        if request.user.is_superuser or request.user.is_staff:
            return None

        cliente, _ = Cliente.objects.get_or_create(user=request.user)

        # Camino rápido sin bloqueo cuando ya existe carrito activo (evita locks innecesarios
        # en lecturas y cualquier inversión de orden de locks con crear_pago).
        carrito = (
            Carrito.objects.filter(cliente=cliente, activo=True)
            .order_by('id')
            .first()
        )
        if carrito is None:
            with transaction.atomic():
                # Mismo orden de bloqueo que vincular_carrito_con_usuario(): Cliente(pk) -> Carrito.
                cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
                carrito = (
                    Carrito.objects.filter(cliente=cliente, activo=True)
                    .order_by('id')
                    .first()
                )
                if carrito is None:
                    carrito = Carrito.objects.create(cliente=cliente, activo=True)

        if vaciar_vencido:
            vaciar_carrito_si_vencio(request, carrito)

        return carrito

    # USUARIO INVITADO
    else:

        session_key = request.session.session_key

        if not session_key:
            request.session.create()
            session_key = request.session.session_key

        carrito, _ = Carrito.objects.get_or_create(
            session_id=session_key,
            activo=True
        )

        return carrito
# carritos/utils.py

def vincular_carrito_con_usuario(request, session_id_previo=None, carrito_sesion=None, colores_sesion=None):
    """
    Vincula el carrito de invitado (sesión) con el carrito del usuario autenticado.
    - Limpia ítems vencidos de un carrito previo del usuario antes de fusionar
    - Fusiona los ítems de invitado sin duplicar BD + sesión y renueva expires_at
    - Sincroniza la sesión con lo que está en BD
    """
    if not request.user.is_authenticated:
        return
    if request.user.is_superuser or request.user.is_staff:
        clear_cart_session(request.session)
        return

    from users.models import Cliente
    from .models import Carrito, CarritoItem
    from productos.models import Variante

    from django.contrib import messages
    from productos.stock import obtener_variante_color, stock_disponible, usa_stock_por_color

    ahora = timezone.now()

    productos_ajustados = []
    fusiono_items = False
    claves_fusionadas_bd = set()

    # Garantizar existencia de Cliente antes de abrir la transacción para no abrir
    # un snapshot REPEATABLE READ previo al bloqueo por PK en MySQL InnoDB.
    cliente, _ = Cliente.objects.get_or_create(user=request.user)

    with transaction.atomic():
        # 1. Bloquear la fila estable de Cliente por PK (record lock puro, sin gap lock en MySQL)
        # y luego buscar/crear su carrito activo sin get_or_create (evita MultipleObjectsReturned).
        cliente = Cliente.objects.select_for_update().get(pk=cliente.pk)
        carrito_user = (
            Carrito.objects.filter(cliente=cliente, activo=True)
            .order_by('id')
            .first()
        )
        if carrito_user is None:
            carrito_user = Carrito.objects.create(cliente=cliente, activo=True)

        # Si el carrito previo del usuario ya había vencido, limpiamos sus ítems viejos antes de
        # fusionar los recién agregados como invitado (nunca borrar los ítems recién fusionados).
        carrito_user_vencido = bool(carrito_user.expires_at and carrito_user.expires_at <= ahora)
        if carrito_user_vencido:
            carrito_user.items.all().delete()
        tenia_items_vigentes = not carrito_user_vencido and carrito_user.items.exists()

        def limitar_al_stock(variante, color_nombre, cantidad_deseada, excluir_item_id=None, ajustados=None):
            """Al fusionar carritos no se puede superar el stock del talle/color ni el stock
            combinado de todas las líneas de una variante con stock compartido."""
            vc = obtener_variante_color(variante, color_nombre)
            if vc is not None:
                ocupado = cantidad_variante_en_carrito_bd(
                    carrito_user, variante.id, color_nombre=vc.color.nombre, excluir_item_id=excluir_item_id
                )
                disponible = max(vc.stock - ocupado, 0)
            elif usa_stock_por_color(variante):
                disponible = max(stock_disponible(variante, color_nombre), 0)
            else:
                ocupado = cantidad_variante_en_carrito_bd(
                    carrito_user, variante.id, color_nombre=None, excluir_item_id=excluir_item_id
                )
                disponible = max(variante.stock - ocupado, 0)
            if cantidad_deseada > disponible:
                destino_ajustados = ajustados if ajustados is not None else productos_ajustados
                destino_ajustados.append(variante.producto.nombre)
                return disponible
            return cantidad_deseada

        # 2. Si hay un carrito anterior de invitado en la BD, bloquearlo por PK (orden fijo:
        # Cliente(pk) -> Carrito invitado(pk)) y fusionarlo SOLO si sigue activo y no está vencido.
        if session_id_previo:
            carrito_invitado_id = (
                Carrito.objects.filter(
                    session_id=session_id_previo,
                    cliente=None,
                    activo=True,
                )
                .order_by('id')
                .values_list('id', flat=True)
                .first()
            )
            carrito_invitado = (
                Carrito.objects.select_for_update()
                .filter(pk=carrito_invitado_id, cliente=None, activo=True)
                .first()
                if carrito_invitado_id
                else None
            )
            if carrito_invitado:
                invitado_vencido = bool(carrito_invitado.expires_at and carrito_invitado.expires_at <= ahora)
                if invitado_vencido:
                    carrito_invitado.items.all().delete()
                else:
                    for item_invitado in carrito_invitado.items.select_related('variante__producto'):
                        if not item_invitado.variante.activa or not item_invitado.variante.producto.activo:
                            item_invitado.delete()
                            continue
                        color_nombre_norm = (item_invitado.color_nombre or '').strip() or None
                        color_hex_norm = _normalize_hex(item_invitado.color_hex)
                        item_key_bd = _make_cart_item_key(
                            item_invitado.variante_id, color_nombre_norm, color_hex_norm
                        )
                        claves_fusionadas_bd.add(item_key_bd)
                        item_existente = buscar_item_carrito(
                            carrito_user,
                            item_invitado.variante_id,
                            color_nombre=color_nombre_norm,
                            color_hex=color_hex_norm,
                        )
                        if item_existente:
                            item_existente.cantidad = limitar_al_stock(
                                item_existente.variante,
                                item_existente.color_nombre or color_nombre_norm,
                                item_existente.cantidad + item_invitado.cantidad,
                                excluir_item_id=item_existente.pk,
                            )
                            if item_existente.cantidad > 0:
                                item_existente.color_nombre = color_nombre_norm or item_existente.color_nombre
                                item_existente.color_hex = color_hex_norm or _normalize_hex(item_existente.color_hex)
                                item_existente.save()
                                fusiono_items = True
                            else:
                                item_existente.delete()
                            item_invitado.delete()
                        else:
                            item_invitado.cantidad = limitar_al_stock(
                                item_invitado.variante, color_nombre_norm, item_invitado.cantidad
                            )
                            if item_invitado.cantidad > 0:
                                item_invitado.carrito = carrito_user
                                item_invitado.color_nombre = color_nombre_norm
                                item_invitado.color_hex = color_hex_norm
                                item_invitado.save()
                                fusiono_items = True
                            else:
                                item_invitado.delete()

                carrito_invitado.activo = False
                carrito_invitado.save(update_fields=['activo'])

        # 3. Procesar lo que traía de la sesión temporal (sin duplicar ítems ya fusionados desde BD)
        items_invitado = carrito_sesion if isinstance(carrito_sesion, dict) else {}
        colores_invitado = colores_sesion if isinstance(colores_sesion, dict) else request.session.get(SESSION_CART_COLORS_KEY)
        if not isinstance(colores_invitado, dict):
            colores_invitado = {}

        for cart_key, qty in items_invitado.items():
            try:
                qty_int = int(qty)
                if qty_int <= 0:
                    continue

                variante_id, _color_token = _parse_cart_item_key(cart_key)
                if not variante_id:
                    continue

                ajustados_item = []
                fusiono_item = False
                # Savepoint por ítem: un error de BD en un ítem revierte solo ese ítem sin romper
                # la transacción principal ni impedir fusionar los restantes.
                with transaction.atomic():
                    variante = Variante.objects.select_related('producto').filter(
                        id=variante_id, activa=True, producto__activo=True
                    ).first()
                    if not variante:
                        continue

                    color_data = colores_invitado.get(str(cart_key)) or {}
                    if isinstance(color_data, str):
                        color_data = {"nombre": color_data, "hex": None}

                    color_nombre = (color_data.get("nombre") or '').strip() or None
                    color_hex = _normalize_hex(color_data.get("hex"))
                    if color_nombre:
                        color_obj = variante.colores.filter(nombre__iexact=color_nombre).first()
                        if color_obj:
                            color_nombre = color_obj.nombre
                            color_hex = _normalize_hex(color_obj.codigo_hex) or color_hex

                    clave_normalizada = _make_cart_item_key(variante.id, color_nombre, color_hex)
                    if str(cart_key) in claves_fusionadas_bd or clave_normalizada in claves_fusionadas_bd:
                        continue

                    item_existente = buscar_item_carrito(
                        carrito_user,
                        variante.id,
                        color_nombre=color_nombre,
                        color_hex=color_hex,
                    )

                    if item_existente:
                        item_existente.cantidad = limitar_al_stock(
                            variante,
                            item_existente.color_nombre or color_nombre,
                            item_existente.cantidad + qty_int,
                            excluir_item_id=item_existente.pk,
                            ajustados=ajustados_item,
                        )
                        if item_existente.cantidad > 0:
                            item_existente.color_nombre = color_nombre or item_existente.color_nombre
                            item_existente.color_hex = color_hex or _normalize_hex(item_existente.color_hex)
                            item_existente.save()
                            fusiono_item = True
                        else:
                            item_existente.delete()
                    else:
                        qty_int = limitar_al_stock(
                            variante, color_nombre, qty_int, ajustados=ajustados_item
                        )
                        if qty_int <= 0:
                            continue
                        precio = precio_unitario_vigente(variante)
                        CarritoItem.objects.create(
                            carrito=carrito_user,
                            variante=variante,
                            color_nombre=color_nombre,
                            color_hex=color_hex,
                            cantidad=qty_int,
                            precio_unitario=precio,
                            precio_total=qty_int * precio
                        )
                        fusiono_item = True

                if ajustados_item:
                    productos_ajustados.extend(ajustados_item)
                if fusiono_item:
                    fusiono_items = True
            except Exception:
                logger.exception('Error al fusionar ítem en carrito de usuario.')
                continue

        # Si ingresaron ítems de invitado a un carrito vacío o vencido, renovar el vencimiento de 1 hora
        # para que get_or_create_cart() en la pantalla siguiente no los borre como "expirados".
        if fusiono_items and not tenia_items_vigentes:
            carrito_user.expires_at = ahora + timedelta(seconds=CART_EXPIRATION_SECONDS)
            carrito_user.save(update_fields=['expires_at'])

    if productos_ajustados:
        messages.warning(
            request,
            'Ajustamos la cantidad de ' + ', '.join(sorted(set(productos_ajustados)))
            + ' en tu carrito al stock disponible.'
        )

    # 4. SINCRONIZACIÓN CRÍTICA: Actualizar sesión con TODO lo que hay en BD y limpiar timer invitado
    sincronizar_sesion_carrito(request.session, carrito_user)

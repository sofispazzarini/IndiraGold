from pedidos.templatetags.moneda import pesos
from .descuentos import calcular_totales, porcentaje_pago
from django.shortcuts import render, get_object_or_404, redirect
from django.urls import reverse
from django.contrib.auth.decorators import login_required, user_passes_test
from django.core.paginator import Paginator
import logging
from django.db import IntegrityError, transaction
from django.contrib import messages
from django.db.models import Sum, Count, Avg, Q, F
from django.db.models.functions import TruncDate
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from .models import (
    Pedido,
    PedidoItem,
    Pago,
    PagoPedido,
    EnvioPedido,
    VentaLocal,
    PagoVentaLocal,
    ConfiguracionEnvio,
    ConfiguracionPago,
    PlanCuotasMercadoPago,
    OpcionEnvioFlex,
    Cambio,
    CambioLinea,
    NotaCredito,
    NotaCreditoItem,
    HistorialModificacionVenta,
)
from carritos.models import Carrito, CarritoItem
from carritos.utils import get_or_create_cart, vincular_carrito_con_usuario
from .models import Pedido, PedidoItem, Gasto, VentaLocal, VentaLocalItem
from .forms import GastoForm, ConfiguracionEnvioForm, ConfiguracionPagoForm

from pedidos.forms import GastoForm, ConfiguracionEnvioForm, ConfiguracionPagoForm
from .models import Gasto, Pedido, PedidoItem
from carritos.models import Carrito, CarritoItem
from carritos.utils import (
    cantidad_variante_en_carrito_bd,
    clear_cart_session,
    get_or_create_cart,
    vincular_carrito_con_usuario,
    get_cart_seconds_left,
    refrescar_precios_carrito,
    precio_unitario_vigente,
    sincronizar_sesion_carrito,
    vaciar_carrito_si_vencio,
)
from config.seguridad import url_segura
from users.models import Cliente, Direccion, direcciones_sin_duplicados
from productos.models import Variante, Oferta
from productos.stock import (
    descontar_stock,
    descontar_stock_lineas,
    obtener_variante_color,
    reponer_stock,
    reponer_stock_lineas,
    stock_disponible,
    usa_stock_por_color,
    validar_stock,
)
from .stock_pedidos import (
    descontar_stock_pedido,
    liberar_reservas_mercado_pago,
    plazo_reserva_mercado_pago,
    reponer_stock_pedido,
    unidades_cambiadas,
    unidades_devolvibles,
    vencer_reservas,
)
import mercadopago
from django.conf import settings
from config.contacto import whatsapp_numero, whatsapp_numero_visible
from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_exempt
from .mercado_pago import base_url, firma_valida, items_preferencia
from django.core.mail import send_mail
from django.conf import settings
from django.db.models import Q
from django.core.paginator import Paginator
import json
import re
import unicodedata
from urllib.parse import quote, urlencode
import uuid
import base64
import io
import qrcode

from django.http import Http404, JsonResponse
from django.views.decorators.http import require_POST
from django.db import transaction
from django.utils.html import escape
from django.utils import timezone
from .servicios_envio import ErrorEnvio, SERVICIOS_CORREO, calcular_paquete_envio, cotizar_correo_argentino
from .costos_cobro import (
    METODOS_PAGO_PRESENCIAL,
    campos_costos_pago,
    datos_retencion_cobro,
    desglose_pago_mercado_pago,
)
from .servicios_ventas import (
    ConflictoConcurrenciaError,
    ESTADOS_PEDIDO_EDITABLES,
    _direccion_actual_pedido,
    _unidades_bloqueadas_pedido_item,
    confirmar_eliminacion_venta_local,
    confirmar_modificacion_pedido,
    confirmar_modificacion_venta_local,
    pedido_tiene_envio,
    preparar_eliminacion_venta_local,
    preparar_modificacion_pedido,
    preparar_modificacion_venta_local,
    recalcular_envio_pedido,
    serializar_resumen_economico,
    validar_pedido_editable,
)
logger = logging.getLogger(__name__)

# Decorador para verificar que es administrador
from config.permisos import admin_required  # noqa: E402 (mismo decorador en todo el panel)


def formato_pesos(valor):
    return pesos(valor)


def leer_monto(valor):
    """Convierte un monto ingresado por el usuario a Decimal con 2 decimales.
    Devuelve None si está vacío, no es numérico o no es finito."""
    if valor is None:
        return None
    try:
        monto = Decimal(str(valor).strip().replace(',', '.'))
    except (InvalidOperation, ValueError):
        return None
    if not monto.is_finite() or abs(monto) >= Decimal('1e12'):
        return None
    return monto.quantize(Decimal('0.01'))


def monto_decimal(valor):
    return Decimal(valor).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def vaciar_carrito_completo(request, carrito):
    """Vacía el carrito de la BD y la sesión completamente."""
    carrito.items.all().delete()
    carrito.activo = False
    carrito.save()
    clear_cart_session(request.session)
    request.session.pop('codigo_descuento', None)
    request.session.pop('descuento_monto', None)
    request.session.modified = True


def buscar_cupon(codigo):
    """(cupon, motivo): el cupón si se puede usar ahora, o None y el motivo por el que no."""
    # Sin espacios: "promo verano" y "PROMOVERANO" son el mismo cupón
    codigo_normalizado = ''.join((codigo or '').split()).upper()
    if not codigo_normalizado:
        return None, None
    cupon = Oferta.objects.filter(
        codigo__iexact=codigo_normalizado,
        es_cupon=True,
    ).first()
    if not cupon:
        # Cupones guardados antes con espacios en el código
        cupon = next(
            (c for c in Oferta.objects.filter(es_cupon=True).exclude(codigo__isnull=True)
             if ''.join((c.codigo or '').split()).upper() == codigo_normalizado),
            None,
        )
    if not cupon:
        return None, 'El código no existe.'
    puede, motivo = cupon.puede_usarse()
    if not puede:
        return None, motivo
    return cupon, None


def obtener_cupon_activo(codigo):
    return buscar_cupon(codigo)[0]


def calcular_descuento_cupon(subtotal, codigo):
    cupon = obtener_cupon_activo(codigo)
    if not cupon:
        return None, Decimal('0.00')
    descuento = monto_decimal(Decimal(subtotal) * Decimal(cupon.descuento) / Decimal(100))
    return cupon, min(descuento, Decimal(subtotal))


def whatsapp_comprobante_url(pedido):
    numero = whatsapp_numero()
    cliente = pedido.cliente
    nombre_completo = f'{cliente.user.first_name} {cliente.user.last_name}'.strip() or cliente.user.username
    email = cliente.user.email or 'Sin email'
    mensaje = (
        f'Hola IndiraGold, te envio el comprobante del pedido #{pedido.id}.\n\n'
        f'Cliente: {nombre_completo}\n'
        f'Email: {email}\n'
        f'Total: {pesos(pedido.total)}'
    )
    return f'https://wa.me/{numero}?text={quote(mensaje)}'


def whatsapp_transferencia_url(pedido):
    numero = whatsapp_numero()
    cliente = pedido.cliente
    nombre_completo = f'{cliente.user.first_name} {cliente.user.last_name}'.strip() or cliente.user.username
    email = cliente.user.email or 'Sin email'
    mensaje = (
        f'Hola IndiraGold, te envio el comprobante de transferencia del pedido #{pedido.id}.\n\n'
        f'Cliente: {nombre_completo}\n'
        f'Email: {email}\n'
        f'Total: {pesos(pedido.total)}'
    )
    return f'https://wa.me/{numero}?text={quote(mensaje)}'


def enviar_email_confirmacion_pedido(pedido):
    """Envía email de confirmación al cliente cuando se crea un pedido."""
    items_pedido = pedido.items.select_related(
        'variante__producto',
        'variante__talle'
    ).prefetch_related('variante__colores')

    productos_html = []
    for item in items_pedido:
        colores = item.color_nombre or ', '.join(
            color.nombre for color in item.variante.colores.all()
        )
        talle = item.variante.talle.nombre if item.variante.talle else 'Sin talle'
        detalle_color = f' - Color: {colores}' if colores else ''
        productos_html.append(
            '<tr>'
            f'<td style="padding:14px 0;border-bottom:1px solid #efe7dc;">'
            f'<strong style="color:#1f1712;">{escape(item.variante.producto.nombre)}</strong>'
            f'<div style="font-size:13px;color:#786b60;margin-top:4px;">'
            f'Talle {escape(talle)}{escape(detalle_color)}'
            f'</div>'
            f'</td>'
            f'<td align="center" style="padding:14px 12px;border-bottom:1px solid #efe7dc;color:#1f1712;">'
            f'{item.cantidad}'
            f'</td>'
            f'<td align="right" style="padding:14px 0;border-bottom:1px solid #efe7dc;color:#1f1712;font-weight:700;">'
            f'{pesos(item.precio_total)}'
            f'</td>'
            '</tr>'
        )

    nombre_cliente = pedido.cliente.user.first_name or pedido.cliente.user.username
    metodo_pago_display = {
        'mercado_pago': 'Mercado Pago',
        'transferencia': 'Transferencia bancaria',
        'efectivo': 'Efectivo en local',
        'mercado_pago_qr': 'QR de Mercado Pago',
    }.get(pedido.metodo_pago, pedido.metodo_pago)

    estado_display = pedido.get_estado_display()
    entrega_display = pedido.get_metodo_entrega_display()

    mensaje_estado = ""
    if pedido.metodo_pago in ['transferencia', 'efectivo', 'mercado_pago_qr']:
        mensaje_estado = """
        <div style="background:#fff8e6;border:1px solid #f5d67a;border-radius:10px;padding:16px;margin:20px 0;">
          <p style="margin:0;color:#8a6d00;font-size:14px;">
            <strong>⏳ Tu pedido está pendiente de confirmación.</strong><br>
            La administradora revisará tu pedido y actualizará el estado. Te notificaremos por email cuando haya novedades.
          </p>
        </div>
        """

    html_email = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#1f1712;padding:28px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:30px;letter-spacing:.04em;color:#d2ad3f;">IndiraGold</div>
                <div style="font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#eee3cf;margin-top:6px;">Confirmación de pedido</div>
              </td>
            </tr>
            <tr>
              <td style="padding:34px 34px 12px;">
                <p style="margin:0 0 18px;font-size:16px;line-height:1.6;">
                  Hola <strong>{escape(nombre_cliente)}</strong>,
                </p>
                <p style="margin:0 0 18px;font-size:16px;line-height:1.6;">
                  Recibimos tu pedido <strong>#{pedido.id}</strong>. Acá te dejamos los detalles:
                </p>

                {mensaje_estado}

                <div style="background:#faf7f2;border-radius:12px;padding:20px;margin:20px 0;">
                  <table style="width:100%;font-size:14px;">
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Método de pago:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;">{escape(metodo_pago_display)}</td>
                    </tr>
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Estado:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;">{escape(estado_display)}</td>
                    </tr>
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Entrega:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;">{escape(entrega_display)}</td>
                    </tr>
                  </table>
                </div>

                <h3 style="margin:28px 0 14px;font-size:14px;text-transform:uppercase;letter-spacing:.1em;color:#6e0e2e;font-weight:700;">
                  Productos
                </h3>
                <table style="width:100%;border-collapse:collapse;font-size:14px;">
                  {''.join(productos_html)}
                </table>

                <div style="border-top:2px solid #1f1712;margin-top:20px;padding-top:16px;text-align:right;">
                  <span style="font-size:14px;color:#786b60;">Total:</span>
                  <span style="font-size:24px;font-weight:700;color:#6e0e2e;margin-left:12px;">{pesos(pedido.total)}</span>
                </div>
              </td>
            </tr>
            <tr>
              <td style="padding:24px 34px 34px;text-align:center;">
                <p style="margin:0;font-size:13px;color:#786b60;">
                  ¿Tenés dudas? Escribinos por WhatsApp al {whatsapp_numero_visible()}
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""

    admin_email = getattr(settings, 'EMAIL_HOST_USER', None)
    if pedido.cliente.user.email:
        send_mail(
            subject=f'Pedido #{pedido.id} - IndiraGold',
            message=f'Recibimos tu pedido #{pedido.id}. Total: {pesos(pedido.total)}. Método de pago: {metodo_pago_display}.',
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', admin_email),
            recipient_list=[pedido.cliente.user.email],
            fail_silently=True,
            html_message=html_email
        )


@login_required
def enviar_comprobante_transferencia(request, pedido_id):
    pedido = get_object_or_404(Pedido, pk=pedido_id, cliente__user=request.user)
    # Solo abre WhatsApp: el carrito ya se vació al crear el pedido (antes borraba el carrito nuevo)
    return redirect(whatsapp_transferencia_url(pedido))


def qr_manual_image_url():
    url = (getattr(settings, 'MERCADO_PAGO_QR_IMAGE_URL', '') or '').strip()
    if not url or 'url-del-qr' in url:
        return ''
    return url


def qr_data_a_imagen_base64(qr_data):
    qr = qrcode.QRCode(version=1, box_size=10, border=4)
    qr.add_data(qr_data)
    qr.make(fit=True)
    img = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')
    return f"data:image/png;base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"


def crear_preferencia_mp(datos):
    try:
        return sdk.preference().create(datos)
    except Exception as error:
        # No registrar el cuerpo de la respuesta ni credenciales del SDK.
        logger.warning('Fallo de transporte de Mercado Pago: %s', type(error).__name__)
        raise ErrorPreferenciaMercadoPago('No pudimos conectar con Mercado Pago. Intentá de nuevo en unos minutos.') from error


def crear_qr_link_pago_mercado_pago(productos, external_reference):
    site_url = base_url()
    preference_response = crear_preferencia_mp({
        "items": productos,
        "external_reference": external_reference,
        "back_urls": {
            "success": f"{site_url}/pedidos/mis-pedidos/",
            "failure": f"{site_url}/pedidos/checkout/",
            "pending": f"{site_url}/pedidos/mis-pedidos/"
        },
        "payment_methods": {
            "excluded_payment_types": [
                {"id": "ticket"},
                {"id": "atm"},
                {"id": "bank_transfer"}
            ]
        }
    })

    if preference_response.get("status") not in [200, 201]:
        mp_error = preference_response.get("response", {})
        detalle = mp_error.get("message") or mp_error.get("error") or str(mp_error)
        # El detalle técnico (en inglés) va al log; al cliente, un mensaje entendible
        logger.warning("Mercado Pago rechazó la preferencia del QR: %s", detalle)
        raise ValueError("Mercado Pago no respondió bien.")

    preference = preference_response.get("response", {})
    init_point = preference.get("init_point")
    if not init_point:
        raise ValueError("Mercado Pago no devolvio el link para generar el QR.")

    return {
        'payment_url': init_point,
        'qr_image': qr_data_a_imagen_base64(init_point),
    }


def normalizar_zona(valor):
    texto = unicodedata.normalize('NFKD', str(valor or ''))
    texto = ''.join(caracter for caracter in texto if not unicodedata.combining(caracter))
    return ' '.join(texto.casefold().split())


def direccion_en_zona_flex(direccion, zonas_flex):
    if not direccion or not zonas_flex:
        return False

    ubicacion = normalizar_zona(
        f'{direccion.ciudad} {direccion.provincia} {direccion.codigo_postal}'
    )

    return any(
        normalizar_zona(zona) in ubicacion
        for zona in zonas_flex
    )


def costo_envio_checkout(metodo_entrega, configuracion_envio):
    if metodo_entrega == 'flex' and configuracion_envio.flex_activo:
        return Decimal(configuracion_envio.costo_flex)
    if metodo_entrega == 'correo' and configuracion_envio.correo_activo:
        return Decimal('0')  # Se cotiza con la API de Correo Argentino
    return Decimal('0')


def normalizar_codigo_postal(codigo_postal):
    """Los 4 números del código postal que se cotizan (ej: "B1900AVW" -> "1900")."""
    codigo_postal = (codigo_postal or '').strip()
    numeros = re.findall(r'\d+', codigo_postal)
    return numeros[0][:4] if numeros else codigo_postal


def elegir_servicio_correo(servicios, codigo=None):
    """Servicio de la cotización con ese código (CP o EP); sin código, el más barato."""
    codigo = (codigo or '').strip().upper()
    if not codigo:
        return servicios[0]  # la cotización está ordenada por precio
    for servicio in servicios:
        if servicio['codigo'] == codigo:
            return servicio
    if codigo in SERVICIOS_CORREO:
        raise ErrorEnvio(
            f'El servicio {SERVICIOS_CORREO[codigo]} ya no está disponible para este envío. '
            'Volvé a cotizar y elegí otra opción.'
        )
    raise ErrorEnvio('Elegí un servicio de Correo Argentino válido.')


def guardar_cotizacion_correo(request, codigo_postal, tipo_entrega, paquete, servicios, elegido):
    request.session['correo_cotizacion'] = {
        'codigo_postal': codigo_postal,
        'tipo_entrega': tipo_entrega,
        'paquete': paquete,
        'servicios': [dict(servicio, precio=str(servicio['precio'])) for servicio in servicios],
        'servicio': elegido['codigo'],
        'servicio_nombre': elegido['nombre'],
    }
    request.session.modified = True


def costo_correo_argentino_desde_sesion(request, codigo_postal, tipo_entrega, items=None, servicio=None):
    """(importe, nombre) del servicio de Correo Argentino elegido (CP o EP; sin servicio, el más
    barato). Los precios son los cotizados por el servidor: se reutiliza la cotización de la sesión
    solo si el código postal, el tipo de entrega y el paquete son los mismos; si no, se recotiza."""
    codigo_postal = normalizar_codigo_postal(codigo_postal)
    cotizacion = request.session.get('correo_cotizacion') or {}
    paquete = calcular_paquete_envio(items or [])
    servicios = cotizacion.get('servicios')
    if not (
        servicios
        and cotizacion.get('codigo_postal') == codigo_postal
        and cotizacion.get('tipo_entrega') == tipo_entrega
        and cotizacion.get('paquete') == paquete
    ):
        servicios = cotizar_correo_argentino(codigo_postal, tipo_entrega, items)

    elegido = elegir_servicio_correo(servicios, servicio)
    guardar_cotizacion_correo(request, codigo_postal, tipo_entrega, paquete, servicios, elegido)
    return monto_decimal(Decimal(str(elegido['precio']))), elegido['nombre']


def crear_envio_pedido(pedido):
    if pedido.metodo_entrega == 'local':
        return None

    if pedido.metodo_entrega == 'flex':
        return EnvioPedido.objects.get_or_create(
            pedido=pedido,
            defaults={
                'proveedor': 'flex',
                'tipo_entrega': 'domicilio',
                'costo': pedido.costo_envio,
            }
        )[0]

    if pedido.metodo_entrega == 'correo':
        envio, created = EnvioPedido.objects.get_or_create(
            pedido=pedido,
            defaults={
                'proveedor': pedido.correo or 'correo_argentino',
                'tipo_entrega': pedido.tipo_correo or 'domicilio',
                'sucursal': pedido.sucursal_correo,
                'sucursal_id': pedido.sucursal_correo_id,
                'costo': pedido.costo_envio,
            }
        )

        return envio

    return None


def url_seguimiento_envio(envio):
    if not envio or not envio.tracking:
        return ''
    if envio.proveedor == 'correo_argentino':
        return 'https://www.correoargentino.com.ar/formularios/e-commerce'
    return ''


def errores_stock_items(lineas):
    """Valida stock (por color cuando corresponde) de una lista de (variante, color_nombre, cantidad),
    sumando las líneas del mismo talle y color. Devuelve una lista de mensajes de error."""
    acumulado = {}
    for variante, color_nombre, cantidad in lineas:
        clave = (variante.id, (color_nombre or '').strip().lower())
        if clave not in acumulado:
            acumulado[clave] = [variante, color_nombre, 0]
        acumulado[clave][2] += cantidad

    errores = []
    for variante, color_nombre, cantidad in acumulado.values():
        try:
            validar_stock(variante, cantidad, color_nombre)
        except ValueError as error:
            errores.append(str(error))
    return errores


def descontar_stock_variante(variante, cantidad, color_nombre=None):
    descontar_stock(variante, cantidad, color_nombre)


class ErrorPreferenciaMercadoPago(Exception):
    """Mercado Pago no creó el link de pago (se deshace el pedido y su reserva)."""


def cambiar_estado_pedido(pedido, nuevo_estado):
    """Aplica un cambio de estado respetando Pedido.TRANSICIONES y moviendo el stock una sola vez
    (Pedido.stock_descontado): los pedidos nuevos ya tienen sus unidades reservadas desde el
    checkout, así que aceptarlos no descuenta de nuevo; solo descuenta un pendiente anterior a la
    reserva o un vencido que se reactiva (si todavía hay stock). Cancelar, rechazar o vencer
    devuelve las unidades. No guarda el pedido. Lanza ValueError si el cambio no está permitido
    o si no alcanza el stock."""
    estado_anterior = pedido.estado
    if nuevo_estado == estado_anterior:
        return False

    if nuevo_estado not in pedido.estados_siguientes():
        nombres = dict(Pedido.ESTADOS)
        raise ValueError(
            f'No se puede pasar un pedido de "{nombres.get(estado_anterior, estado_anterior)}" '
            f'a "{nombres.get(nuevo_estado, nuevo_estado)}".'
        )

    if nuevo_estado == 'aceptado':
        try:
            descontar_stock_pedido(pedido)
        except ValueError as error:
            if estado_anterior == 'vencido':
                raise ValueError(f'No se puede reactivar el pedido: ya no hay stock suficiente. {error}')
            raise

    if nuevo_estado in ('cancelado', 'rechazado', 'vencido'):
        reponer_stock_pedido(pedido)

    # Un pedido cancelado, rechazado o vencido ya no se cobra
    if nuevo_estado in ('cancelado', 'rechazado', 'vencido'):
        pedido.deuda = Decimal('0.00')
    elif estado_anterior == 'vencido':
        # Al reactivarlo vuelve a deber lo que no pagó
        pedido.deuda = max(pedido.total - pedido.monto_pagado, Decimal('0.00'))

    pedido.estado = nuevo_estado
    return True


def direccion_editada(pedido):
    """Dirección escrita a mano en Editar pedido; el texto "None" que quedó guardado antes cuenta como vacío."""
    texto = (pedido.direccion_info or '').strip()
    return '' if texto.lower() == 'none' else texto


def texto_sin_acentos(texto):
    """Minúsculas y sin tildes, para buscar "Rodriguez" y encontrar "Rodríguez"."""
    import unicodedata
    texto = unicodedata.normalize('NFKD', (texto or '').lower())
    return ''.join(c for c in texto if not unicodedata.combining(c))


@admin_required
def gestion_pedidos(request):
    """
    Listado de pedidos realizados con filtro opcional por estado.
    """
    pedidos = Pedido.objects.select_related('cliente__user', 'opcion_flex').order_by('-created_at')
    
    # Filtrar por estado si se proporciona
    estado = request.GET.get('estado', '')
    if estado:
        pedidos = pedidos.filter(estado=estado)
    q = request.GET.get('q', '').strip()

    if q:
        # Por nombre y apellido juntos, DNI, email o n.º de pedido, sin distinguir acentos ni mayúsculas
        # ("Rodriguez" encuentra "Rodríguez", "#7" o "7" encuentra el pedido 7)
        terminos = texto_sin_acentos(q).replace('#', ' ').split()
        coincidencias = []
        for pedido_id, nombre, apellido, email, dni in pedidos.values_list(
            'id', 'cliente__user__first_name', 'cliente__user__last_name', 'cliente__user__email', 'cliente__dni'
        ):
            texto = texto_sin_acentos(f'{nombre or ""} {apellido or ""} {email or ""} {dni or ""}')
            # Un número corto es un n.º de pedido (no se busca dentro de DNIs ni teléfonos)
            if all(
                termino == str(pedido_id) if termino.isdigit() and len(termino) < 7 else termino in texto
                for termino in terminos
            ):
                coincidencias.append(pedido_id)
        pedidos = pedidos.filter(id__in=coincidencias)
    # Paginación
    paginator = Paginator(pedidos, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Estados disponibles para el filtro
    estados_disponibles = Pedido.ESTADOS
    
    # Filtros activos para los links de la paginación (si no, al cambiar de página se pierden)
    filtros = {clave: valor for clave, valor in (('estado', estado), ('q', q)) if valor}
    context = {
        'page_obj': page_obj,
        'pedidos': page_obj.object_list,
        'estado_filtro': estado,
        'estado': estado,
        'q': q,
        'filtros_query': f"&{urlencode(filtros)}" if filtros else '',
        'estados': estados_disponibles,
    }
    
    return render(request, 'pedidos/gestion_pedidos.html', context)


@admin_required
def historial_cliente(request, cliente_id):
    """
    Muestra el historial de pedidos de un cliente (solo accesible por administradores).
    """
    cliente = get_object_or_404(Cliente.objects.select_related('user'), pk=cliente_id)
    cerrados = ('cancelado', 'rechazado', 'vencido')

    # Pedidos online y ventas en el local, juntos y ordenados por fecha (antes solo pedidos)
    compras = [
        {
            'tipo': f'Pedido {pedido.get_tipo_venta_display().lower()}',
            'id': pedido.id,
            'total': pedido.total,
            'pagado': pedido.monto_pagado,
            'saldo': Decimal('0.00') if pedido.estado in cerrados else (pedido.deuda or Decimal('0.00')),
            'estado': pedido.get_estado_display(),
            'cuenta': pedido.estado not in cerrados and pedido.estado != 'pendiente',
            'fecha': pedido.created_at,
            'items': pedido.items.count(),
            'url': reverse('pedidos:detalle_pedido', args=[pedido.id]),
        }
        for pedido in Pedido.objects.filter(cliente=cliente)
    ] + [
        {
            'tipo': 'Venta en el local',
            'id': venta.id,
            'total': venta.total,
            'pagado': venta.monto_pagado,
            'saldo': venta.saldo_pendiente,
            'estado': venta.get_estado_pago_display(),
            'cuenta': True,
            'fecha': venta.created_at,
            'items': venta.items.count(),
            'url': f"{reverse('pedidos:ventas_presenciales')}?venta={venta.id}",
        }
        for venta in VentaLocal.objects.filter(cliente=cliente, eliminada=False)
    ]
    compras.sort(key=lambda compra: compra['fecha'], reverse=True)
    validas = [compra for compra in compras if compra['cuenta']]

    # Paginación
    paginator = Paginator(compras, 10)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'cliente': cliente,
        'nombre_cliente': f'{cliente.user.first_name} {cliente.user.last_name}'.strip() or cliente.user.username,
        'page_obj': page_obj,
        'pedidos': page_obj.object_list,
        'total_comprado': sum((compra['total'] for compra in validas), Decimal('0.00')),
        'total_pagado': sum((compra['pagado'] for compra in validas), Decimal('0.00')),
        'total_saldo': sum((compra['saldo'] for compra in validas), Decimal('0.00')),
    }

    return render(request, 'pedidos/historial_cliente.html', context)


@admin_required
def listado_gastos(request):
    """
    Listado de gastos adicionales del negocio.
    """
    gastos = Gasto.objects.all().order_by('-fecha', '-created_at')

    # Paginación
    paginator = Paginator(gastos, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    # Total de gastos
    total_gastos = Gasto.objects.aggregate(total=Sum('monto'))['total'] or 0

    context = {
        'page_obj': page_obj,
        'gastos': page_obj.object_list,
        'total_gastos': total_gastos,
    }
    return render(request, 'pedidos/listado_gastos.html', context)


def deudas_pendientes(q=''):
    """Deudas a cobrar: pedidos confirmados con saldo (no pendientes de confirmación ni
    cancelados, rechazados o vencidos) y ventas presenciales con saldo. Ordenadas por monto."""
    pedidos_con_deuda = Pedido.objects.filter(
        deuda__gt=0
    ).exclude(
        estado__in=['pendiente', 'cancelado', 'rechazado', 'vencido']
    ).select_related('cliente__user')

    ventas_con_deuda = VentaLocal.objects.filter(
        saldo_pendiente__gt=0,
        eliminada=False,
    ).select_related('cliente__user')

    q = (q or '').strip()
    if q:
        filtro_cliente = (
            Q(cliente__user__first_name__icontains=q) |
            Q(cliente__user__last_name__icontains=q) |
            Q(cliente__dni__icontains=q) |
            Q(id__icontains=q)
        )
        pedidos_con_deuda = pedidos_con_deuda.filter(filtro_cliente)
        ventas_con_deuda = ventas_con_deuda.filter(filtro_cliente)

    deudas = [
        {
            'tipo': 'Pedido',
            'id': pedido.id,
            'cliente': pedido.cliente,
            'fecha': pedido.created_at,
            'total': pedido.total,
            'pagado': pedido.monto_pagado,
            'pendiente': pedido.deuda,
            'url': reverse('pedidos:detalle_pedido', args=[pedido.id]),
        }
        for pedido in pedidos_con_deuda
    ] + [
        {
            'tipo': 'Venta local',
            'id': venta.id,
            'cliente': venta.cliente,
            'fecha': venta.created_at,
            'total': venta.total,
            'pagado': venta.monto_pagado,
            'pendiente': venta.saldo_pendiente,
            'url': f"{reverse('pedidos:ventas_presenciales')}?venta={venta.id}",
        }
        for venta in ventas_con_deuda
    ]
    deudas.sort(key=lambda deuda: deuda['pendiente'], reverse=True)
    return deudas


@admin_required
def listado_deudas(request):
    """
    Listado de deudas pendientes: pedidos online y ventas presenciales con saldo.
    """
    q = request.GET.get('q', '').strip()
    deudas = deudas_pendientes(q)
    total_deudas = sum((deuda['pendiente'] for deuda in deudas), Decimal('0.00'))

    context = {
        'deudas': deudas,
        'total_deudas': total_deudas,
        'cantidad': len(deudas),
        'q': q,
    }
    return render(request, 'pedidos/listado_deudas.html', context)


@admin_required
def crear_gasto(request):
    """
    Permite al administrador registrar un gasto adicional.
    Criterio: el admin ingresa monto y descripción y se guarda el gasto.
    """
    if request.method == 'POST':
        form = GastoForm(request.POST)
        if form.is_valid():
            form.save()
            messages.success(request, 'Gasto registrado correctamente.')
            return redirect('pedidos:listado_gastos')
        else:
            messages.error(request, 'Por favor corrija los errores en el formulario.')
    else:
        form = GastoForm(initial={'fecha': datetime.now().date()})

    context = {
        'form': form,
    }
    return render(request, 'pedidos/crear_gasto.html', context)


@admin_required
def eliminar_gasto(request, gasto_id):
    """
    Elimina un gasto registrado.
    """
    gasto = get_object_or_404(Gasto, id=gasto_id)
    if request.method == 'POST':
        descripcion = gasto.descripcion
        gasto.delete()
        messages.success(request, f'Gasto "{descripcion}" eliminado correctamente.')
    return redirect('pedidos:listado_gastos')


def opciones_variantes_con_stock():
    """Opciones "<variante_id>|<color>" de talles (y colores, si el talle tiene stock por color)
    con stock de productos activos y no archivados, para cambios o edición de ventas y pedidos."""
    opciones = []
    for variante in Variante.objects.filter(
        activa=True,
        stock__gt=0,
        producto__archivado=False,
        producto__activo=True,
    ).select_related('producto', 'talle').prefetch_related('variante_colores__color').order_by('producto__nombre', 'talle__nombre'):
        colores_activos = [vc for vc in variante.variante_colores.all() if vc.activo]
        etiqueta = f'{variante.producto.nombre} - Talle {variante.talle.nombre}'
        precio_vigente = float(precio_unitario_vigente(variante))
        if colores_activos:
            for vc in colores_activos:
                if vc.stock > 0:
                    opciones.append({
                        'valor': f'{variante.id}|{vc.color.nombre}',
                        'variante_id': variante.id,
                        'color': vc.color.nombre,
                        'stock': vc.stock,
                        'precio': precio_vigente,
                        'etiqueta': f'{etiqueta} - {vc.color.nombre} (Stock: {vc.stock})',
                    })
        else:
            opciones.append({
                'valor': f'{variante.id}|',
                'variante_id': variante.id,
                'color': '',
                'stock': variante.stock,
                'precio': precio_vigente,
                'etiqueta': f'{etiqueta} (Stock: {variante.stock})',
            })
    return opciones


def serializar_historial_modificaciones(queryset):
    registros = []
    for h in queryset.select_related('usuario').order_by('-fecha', '-id'):
        usuario_nombre = ''
        if h.usuario:
            usuario_nombre = h.usuario.get_full_name() or h.usuario.username
        registros.append({
            'id': h.pk,
            'tipo_operacion': h.tipo_operacion,
            'tipo_label': h.get_tipo_operacion_display(),
            'fecha': timezone.localtime(h.fecha).strftime('%d/%m/%Y %H:%M'),
            'usuario': usuario_nombre,
            'motivo': h.motivo,
            'total_anterior': float(h.total_anterior),
            'total_nuevo': float(h.total_nuevo),
            'diferencia_economica': float(h.diferencia_economica),
            'costo_envio_anterior': float(h.costo_envio_anterior) if h.costo_envio_anterior is not None else None,
            'costo_envio_nuevo': float(h.costo_envio_nuevo) if h.costo_envio_nuevo is not None else None,
            'monto_pagado': float(h.monto_pagado_al_momento),
            'saldo_pendiente_nuevo': float(h.saldo_pendiente_nuevo),
            'saldo_a_favor_nuevo': float(h.saldo_a_favor_nuevo),
            'movimientos_stock': h.movimientos_stock or [],
            'datos_anteriores': h.datos_anteriores or {},
            'datos_nuevos': h.datos_nuevos or {},
        })
    return registros


@admin_required
def detalle_pedido(request, pedido_id):
    """
    Muestra el detalle completo de un pedido.
    """
    from productos.models import Variante

    pedido = get_object_or_404(
        Pedido.objects.select_related('cliente', 'cliente__user', 'envio').prefetch_related(
            'items__variante__producto',
            'items__variante__talle',
            'items__variante__colores',
            'pagos_registrados',
            'cambios__producto_devuelto',
            'cambios__producto_entregado',
            'cambios__variante_devuelta__talle',
            'cambios__variante_entregada__talle',
            'notas_credito',
            'historial_modificaciones__usuario',
        ),
        pk=pedido_id,
    )
    pago = getattr(pedido, 'pago', None)
    pagos_registrados = pedido.pagos_registrados.all()
    saldo_pendiente = max(pedido.total - pedido.monto_pagado, Decimal('0.00'))
    saldo_a_favor = pedido.saldo_a_favor

    puede_editar = True
    motivo_bloqueo_edicion = ''
    try:
        validar_pedido_editable(pedido)
    except ValueError as error:
        puede_editar = False
        motivo_bloqueo_edicion = str(error)

    # Talles (y colores, si el talle tiene stock por color) disponibles para cambios
    variantes_disponibles = opciones_variantes_con_stock()

    context = {
        'pedido': pedido,
        'pago': pago,
        'pagos_registrados': pagos_registrados,
        'retencion_pagos_registrados': sum((p.retencion or Decimal('0.00') for p in pagos_registrados), Decimal('0.00')),
        'neto_pagos_registrados': sum((p.neto for p in pagos_registrados), Decimal('0.00')),
        'saldo_pendiente': saldo_pendiente,
        'saldo_a_favor': saldo_a_favor,
        'puede_editar': puede_editar,
        'motivo_bloqueo_edicion': motivo_bloqueo_edicion,
        'pedido_tiene_envio': pedido_tiene_envio(pedido),
        'historial_modificaciones': pedido.historial_modificaciones.select_related('usuario').all(),
        'subtotal_items': sum((item.precio_total for item in pedido.items.all()), Decimal('0.00')),
        'items_devolvibles': [(item, unidades_devolvibles(item)) for item in pedido.items.all()],
        'admite_nota_credito': pedido.estado in Pedido.ESTADOS_CON_STOCK_DESCONTADO,
        'items_cambiables': [(item, unidades_cambiables(item)) for item in pedido.items.all()],
        'items': pedido.items.all(),
        'variantes_disponibles': variantes_disponibles,
    }
    return render(request, 'pedidos/detalle_pedido.html', context)


@admin_required
def editar_pedido(request, pedido_id):
    """Edición segura de pedidos web (ítems, variantes, cantidades y envío con recálculo real).
    - GET: pantalla de edición con previsualización y confirmación previa.
    - POST JSON: flujo en 2 pasos (confirmar=False previsualiza y devuelve operacion_id/estado_hash;
      confirmar=True aplica atómicamente y registra HistorialModificacionVenta).
    - POST formulario clásico: compatibilidad retroactiva pasando por el mismo motor seguro."""
    pedido = get_object_or_404(
        Pedido.objects.select_related('cliente__user', 'envio', 'direccion', 'opcion_flex'),
        pk=pedido_id,
    )

    es_json = (request.content_type or '').startswith('application/json')

    try:
        validar_pedido_editable(pedido)
    except ValueError as error:
        if es_json:
            return JsonResponse({'success': False, 'error': str(error)}, status=400)
        messages.error(request, str(error))
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    if request.method == 'POST' and es_json:
        try:
            datos = json.loads(request.body or b'{}')
        except (json.JSONDecodeError, ValueError):
            datos = None
        if not isinstance(datos, dict):
            return JsonResponse({'success': False, 'error': 'Formato de datos inválido.'}, status=400)

        if not datos.get('confirmar'):
            try:
                plan = preparar_modificacion_pedido(pedido, datos)
            except ValueError as error:
                return JsonResponse({'success': False, 'error': str(error)}, status=400)
            envio_plan = plan['envio_plan']
            return JsonResponse({
                'success': True,
                'confirmado': False,
                'operacion_id': uuid.uuid4().hex,
                'estado_hash': plan['estado_hash'],
                'resumen': {
                    'cambios_items': plan['cambios_detalle'],
                    'movimientos_stock': plan['movimientos_previstos'],
                    'economico': serializar_resumen_economico(plan['economico']),
                    'subtotal_nuevo': str(plan['subtotal_nuevo']),
                    'descuento_monto_nuevo': str(plan['descuento_monto_nuevo']),
                    'descuento_pago_porcentaje': str(plan['descuento_pago_porcentaje']),
                    'descuento_pago_monto_nuevo': str(plan['descuento_pago_monto_nuevo']),
                    'envio': {
                        'aplica_envio': envio_plan['aplica_envio'],
                        'cambio_metodo': envio_plan.get('cambio_metodo', False),
                        'metodo_entrega_nuevo': envio_plan.get('metodo_entrega_nuevo', pedido.metodo_entrega),
                        'envio_modificado': envio_plan['envio_modificado'],
                        'costo_original': str(envio_plan['costo_original']),
                        'costo_nuevo': str(envio_plan['costo_nuevo']),
                        'diferencia_envio': str(envio_plan['diferencia_envio']),
                        'detalle_servicio': envio_plan['detalle_servicio'],
                        'datos_envio': envio_plan['datos_envio'],
                        'servicios_disponibles': envio_plan['servicios_disponibles'],
                    },
                },
            })

        try:
            resultado = confirmar_modificacion_pedido(pedido.pk, datos, request.user)
        except ConflictoConcurrenciaError as error:
            return JsonResponse({'success': False, 'error': str(error)}, status=409)
        except ValueError as error:
            return JsonResponse({'success': False, 'error': str(error)}, status=400)
        except Exception:
            logger.exception('Error inesperado al modificar el pedido %s', pedido.pk)
            return JsonResponse(
                {'success': False, 'error': 'No pudimos guardar los cambios del pedido. Probá de nuevo.'},
                status=400,
            )

        return JsonResponse({
            'success': True,
            'confirmado': True,
            'duplicado': resultado['duplicado'],
            'mensaje': (
                'Esta modificación ya estaba registrada; no se aplicó de nuevo.'
                if resultado['duplicado']
                else 'Pedido actualizado correctamente.'
            ),
            'redirect_url': reverse('pedidos:detalle_pedido', args=[pedido.pk]),
            **{k: v for k, v in resultado.items() if k != 'duplicado'},
        })

    if request.method == 'POST':
        # Compatibilidad con formulario tradicional (pasa por las mismas validaciones de seguridad)
        ids_a_eliminar = set(request.POST.getlist('eliminar_item'))
        items_payload = []
        for item in PedidoItem.objects.filter(pedido=pedido).select_related('variante'):
            try:
                nueva_cantidad = int(request.POST.get(f'cantidad_{item.id}', item.cantidad))
            except (TypeError, ValueError):
                nueva_cantidad = item.cantidad
            if str(item.id) in ids_a_eliminar or nueva_cantidad <= 0:
                continue
            items_payload.append({
                'item_id': item.id,
                'variante_id': item.variante_id,
                'color': item.color_nombre or '',
                'cantidad': nueva_cantidad,
            })

        variante_valor = request.POST.get('nueva_variante_id') or ''
        cantidad_nueva = request.POST.get('nueva_cantidad')
        if variante_valor and cantidad_nueva:
            variante_id, _, color_nuevo = variante_valor.partition('|')
            try:
                cantidad_nueva_int = int(cantidad_nueva)
            except (TypeError, ValueError):
                cantidad_nueva_int = 0
            if variante_id.isdigit() and cantidad_nueva_int > 0:
                items_payload.append({
                    'variante_id': int(variante_id),
                    'color': color_nuevo,
                    'cantidad': cantidad_nueva_int,
                })

        envio_payload = {}
        for campo in ('metodo_entrega', 'direccion_id', 'calle_numero', 'localidad', 'provincia', 'codigo_postal', 'opcion_flex_id', 'tipo_correo', 'servicio_correo', 'sucursal_correo', 'sucursal_correo_id'):
            if campo in request.POST and request.POST.get(campo) != '':
                envio_payload[campo] = request.POST.get(campo)

        nuevo_estado = request.POST.get('estado', pedido.estado)
        motivo_form = (request.POST.get('motivo') or '').strip() or 'Edición desde formulario de pedido'

        try:
            datos_mod = {
                'items': items_payload,
                'envio': envio_payload,
                'motivo': motivo_form,
                'operacion_id': uuid.uuid4().hex,
                'confirmar': True,
            }
            hay_cambios_mod = True
            try:
                preparar_modificacion_pedido(pedido, datos_mod)
            except ValueError as err_prep:
                if 'No realizaste ningún cambio' in str(err_prep):
                    hay_cambios_mod = False
                else:
                    raise

            if hay_cambios_mod:
                confirmar_modificacion_pedido(pedido.pk, datos_mod, request.user)

            if nuevo_estado in dict(Pedido.ESTADOS) and nuevo_estado != pedido.estado:
                with transaction.atomic():
                    bloqueado = Pedido.objects.select_for_update().get(pk=pedido.pk)
                    cambiar_estado_pedido(bloqueado, nuevo_estado)
                    bloqueado.save()
        except ValueError as error:
            messages.error(request, str(error))
            return redirect('pedidos:editar_pedido', pedido_id=pedido.id)

        messages.success(request, 'Pedido actualizado correctamente.')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    # GET: mostrar pantalla completa de edición de pedido web
    variantes_disponibles = opciones_variantes_con_stock()
    items_qs = list(
        pedido.items.all().select_related('variante__producto', 'variante__talle').prefetch_related('variante__variante_colores__color')
    )
    items_info = []
    for it in items_qs:
        bloqueadas = _unidades_bloqueadas_pedido_item(it)
        tiene_nc = it.devoluciones.exists()
        colores_var = [
            {'nombre': vc.color.nombre, 'stock': vc.stock}
            for vc in it.variante.variante_colores.all()
            if vc.activo
        ]
        items_info.append({
            'id': it.id,
            'variante_id': it.variante_id,
            'producto': it.variante.producto.nombre,
            'codigo': it.variante.producto.codigo,
            'talle': it.variante.talle.nombre,
            'color': it.color_nombre or '',
            'cantidad': it.cantidad,
            'precio_unitario': float(it.precio_unitario),
            'precio_total': float(it.precio_total),
            'bloqueadas': bloqueadas,
            'tiene_nc': tiene_nc,
            'colores_variante': colores_var,
        })

    direcciones_cliente = direcciones_sin_duplicados(
        pedido.cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero')
    )
    opciones_flex = OpcionEnvioFlex.objects.filter(activo=True)
    direccion_actual = _direccion_actual_pedido(pedido)

    context = {
        'pedido': pedido,
        'items': items_qs,
        'items_json': json.dumps(items_info),
        'variantes_disponibles': variantes_disponibles,
        'variantes_json': json.dumps(variantes_disponibles),
        'pedido_tiene_envio': pedido_tiene_envio(pedido),
        'direccion_actual': direccion_actual,
        'direcciones_cliente': direcciones_cliente,
        'opciones_flex': opciones_flex,
        'saldo_pendiente': max(pedido.total - pedido.monto_pagado, Decimal('0.00')),
        'saldo_a_favor': pedido.saldo_a_favor,
        'estados_editables': ESTADOS_PEDIDO_EDITABLES,
        'estados_no_editables': [e for e, _ in Pedido.ESTADOS if e not in ESTADOS_PEDIDO_EDITABLES],
        'historial_modificaciones': pedido.historial_modificaciones.select_related('usuario').all(),
    }
    return render(request, 'pedidos/editar_pedido.html', context)


@admin_required
@require_POST
def recalcular_envio_pedido_view(request, pedido_id):
    """Recalcula el costo de envío para un pedido web con envío sin guardar cambios.
    Devuelve costo original, nuevo costo y diferencia exacta usando Flex o Correo Argentino real."""
    pedido = get_object_or_404(
        Pedido.objects.select_related('cliente', 'envio', 'direccion', 'opcion_flex'),
        pk=pedido_id,
    )
    try:
        validar_pedido_editable(pedido)
    except ValueError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=400)

    try:
        datos = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        datos = None
    if not isinstance(datos, dict):
        return JsonResponse({'success': False, 'error': 'Formato de datos inválido.'}, status=400)

    items_propuestos = None
    if isinstance(datos.get('items'), list) and datos['items']:
        items_propuestos = []
        for entrada in datos['items']:
            var_id = str(entrada.get('variante_id') or '').strip()
            cant = leer_cantidad(entrada.get('cantidad'))
            if var_id.isdigit() and cant:
                variante = Variante.objects.select_related('producto').filter(pk=int(var_id)).first()
                if variante:
                    items_propuestos.append({'variante': variante, 'cantidad': cant})

    try:
        resultado = recalcular_envio_pedido(
            pedido,
            datos_envio=datos.get('envio') if isinstance(datos.get('envio'), dict) else datos,
            items_propuestos=items_propuestos,
            forzar_recalculo=True,
        )
    except ValueError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=400)

    return JsonResponse({
        'success': True,
        'aplica_envio': resultado['aplica_envio'],
        'cambio_metodo': resultado.get('cambio_metodo', False),
        'metodo_entrega_nuevo': resultado.get('metodo_entrega_nuevo', pedido.metodo_entrega),
        'costo_original': str(resultado['costo_original']),
        'costo_nuevo': str(resultado['costo_nuevo']),
        'diferencia_envio': str(resultado['diferencia_envio']),
        'detalle_servicio': resultado['detalle_servicio'],
        'servicios_disponibles': resultado['servicios_disponibles'],
        'datos_envio': resultado['datos_envio'],
    })

def quitar_items_no_disponibles(request, carrito):
    """Productos o talles que el admin desactivó después de que el cliente los agregó: se sacan
    del carrito con un aviso (antes se podían comprar igual). Devuelve True si quitó alguno."""
    if carrito is None:
        return False
    no_disponibles = [
        item for item in carrito.items.select_related('variante__producto', 'variante__talle')
        if not item.variante.activa or not item.variante.producto.activo
    ]
    for item in no_disponibles:
        messages.warning(
            request,
            f'{item.variante.producto.nombre} (talle {item.variante.talle.nombre}) ya no está disponible '
            'y lo quitamos de tu carrito.'
        )
        item.delete()
    return bool(no_disponibles)


@login_required
def checkout_view(request):
    # Administradores no pueden hacer checkout
    if request.user.is_superuser or request.user.is_staff:
        messages.error(request, "Los administradores no pueden realizar compras.")
        return redirect("home:home")

    carrito = get_or_create_cart(request)
    if carrito is None:
        messages.error(request, "No se pudo acceder al carrito.")
        return redirect("home:home")

    # Precios al día (ofertas, cambios de precio) antes de mostrar el resumen
    refrescar_precios_carrito(carrito)
    quitar_items_no_disponibles(request, carrito)

    # Traemos los items con sus variantes y fotos
    items = carrito.items.all().select_related('variante__producto', 'variante__talle')
    configuracion_envio = ConfiguracionEnvio.actual()
    configuracion_pago = ConfiguracionPago.actual()
    planes_cuotas = configuracion_pago.planes_cuotas.filter(activo=True)
    cliente, _ = Cliente.objects.get_or_create(user=request.user)
    direcciones = direcciones_sin_duplicados(cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero'))

    # Opciones de Flex múltiples
    opciones_flex = OpcionEnvioFlex.objects.filter(activo=True)

    # Para compatibilidad con código existente
    zonas_flex = configuracion_envio.zonas_flex_lista
    if opciones_flex:
        # Cada dirección lleva las opciones Flex que la cubren; el checkout filtra según la opción elegida
        direcciones_flex = []
        for direccion in direcciones:
            ids = [str(opcion.id) for opcion in opciones_flex if opcion.incluye_direccion(direccion)]
            if ids:
                direccion.opciones_flex_ids = ','.join(ids)
                direcciones_flex.append(direccion)
    else:
        direcciones_flex = [
            direccion
            for direccion in direcciones
            if direccion_en_zona_flex(direccion, zonas_flex)
        ]
    etiquetas_direcciones = sorted({direccion.etiqueta for direccion in direcciones}, key=str.casefold)
    etiquetas_flex = sorted({direccion.etiqueta for direccion in direcciones_flex}, key=str.casefold)
    
    subtotal = sum(
        item.subtotal for item in items
    )
    codigo_descuento = request.session.get('codigo_descuento', '')
    cupon, descuento_monto = calcular_descuento_cupon(subtotal, codigo_descuento)
    subtotal_con_descuento = subtotal - descuento_monto
    return render(request, 'pedidos/checkout.html', {
        'items': items,
        'subtotal': subtotal,
        'total': subtotal_con_descuento,
        'carrito': carrito,
        'configuracion_envio': configuracion_envio,
        'configuracion_pago': configuracion_pago,
        'planes_cuotas': planes_cuotas,
        'precio_flex': configuracion_envio.costo_flex,
        'precio_correo': None,  # Se cotiza con la API
        'zonas_flex': zonas_flex,
        'direcciones': direcciones,
        'direcciones_flex': direcciones_flex,
        'etiquetas_direcciones': etiquetas_direcciones,
        'etiquetas_flex': etiquetas_flex,
        'opciones_flex': opciones_flex,
        'codigo_descuento': cupon.codigo if cupon else '',
        'descuento_porcentaje': cupon.descuento if cupon else 0,
        'descuento_monto': descuento_monto,
        'cart_expires_in': get_cart_seconds_left(request.session, carrito),
    })
# pedidos/views.py

@login_required
@transaction.atomic
def confirmar_pedido(request):
    # Flujo viejo: creaba el pedido y descontaba stock sin pasar por el checkout (sin pago,
    # sin validar stock por color y sin reponer al cancelar). Todas las compras van por el checkout.
    return redirect('pedidos:checkout')
    # 1. USAR get_or_create_cart para traer los datos reales de la base de datos
    carrito = get_or_create_cart(request)
    items_del_carrito = carrito.items.all().select_related('variante__producto', 'variante__talle')

    # Si el carrito está vacío, redirigimos usando home:home (con los dos puntos)
    if not items_del_carrito.exists():
        messages.error(request, "Tu carrito está vacío.")
        return redirect("home:home") # <-- ACÁ ESTABA EL ERROR DE LA LÍNEA 215

    # 2. Procesamos el pedido (esta es la info que ahora sí va a llegar bien)

    if request.method == 'POST':
        metodo = request.POST.get('metodo_entrega')
        es_regalo = request.POST.get('es_regalo') == '1'
        configuracion_envio = ConfiguracionEnvio.actual()
        opcion_flex_id = request.POST.get('opcion_flex_id')
        opcion_flex = None
        costo_envio = Decimal('0')
        servicio_correo_nombre = None

        cliente, _ = Cliente.objects.get_or_create(user=request.user)
        subtotal_productos = sum(item.precio_total for item in items_del_carrito)
        codigo_descuento = request.POST.get('codigo_descuento') or request.session.get('codigo_descuento')
        cupon, descuento_monto = calcular_descuento_cupon(subtotal_productos, codigo_descuento)
        total_productos_con_descuento = subtotal_productos - descuento_monto
        direccion = None

        if metodo == 'flex':
            direccion = Direccion.objects.filter(
                id=request.POST.get('direccion_id'),
                cliente=cliente
            ).first()

            # Validar con opción Flex específica si existe
            if opcion_flex_id:
                try:
                    opcion_flex = OpcionEnvioFlex.objects.get(id=opcion_flex_id, activo=True)
                    if not opcion_flex.incluye_direccion(direccion):
                        messages.error(request, f'La dirección seleccionada no está dentro de las zonas de {opcion_flex.nombre}.')
                        return redirect("pedidos:checkout")
                    costo_envio = opcion_flex.costo_actual
                except OpcionEnvioFlex.DoesNotExist:
                    messages.error(request, 'La opción de envío seleccionada no es válida.')
                    return redirect("pedidos:checkout")
            else:
                # Fallback a configuración legacy
                if not direccion_en_zona_flex(direccion, configuracion_envio.zonas_flex_lista):
                    messages.error(request, 'La dirección seleccionada no está dentro de las zonas de Envío Flex.')
                    return redirect("pedidos:checkout")
                costo_envio = costo_envio_checkout(metodo, configuracion_envio)
        elif metodo == 'correo':
            if not configuracion_envio.correo_activo:
                messages.error(request, 'El envio por correo no esta disponible en este momento.')
                return redirect("pedidos:checkout")
            if request.POST.get('tipo_correo') == 'domicilio':
                direccion = Direccion.objects.filter(
                    id=request.POST.get('direccion_correo_id'),
                    cliente=cliente
                ).first()
            if request.POST.get('tipo_correo') == 'domicilio' and not direccion:
                messages.error(request, 'Selecciona una direccion para el envio por correo.')
                return redirect("pedidos:checkout")
            if request.POST.get('tipo_correo') == 'sucursal' and not request.POST.get('sucursal_correo'):
                messages.error(request, 'Indica la sucursal para retirar el envio.')
                return redirect("pedidos:checkout")
            if request.POST.get('correo') == 'correo_argentino':
                codigo_postal_cotizacion = direccion.codigo_postal if direccion else request.POST.get('codigo_postal_sucursal')
                if not codigo_postal_cotizacion:
                    messages.error(request, 'Indica el codigo postal para cotizar Correo Argentino.')
                    return redirect("pedidos:checkout")
                try:
                    costo_envio, servicio_correo_nombre = costo_correo_argentino_desde_sesion(
                        request,
                        codigo_postal_cotizacion,
                        request.POST.get('tipo_correo') or 'domicilio',
                        items_del_carrito,
                        request.POST.get('servicio_correo'),
                    )
                except ErrorEnvio as error:
                    messages.error(request, str(error))
                    return redirect("pedidos:checkout")

        # VALIDACIÓN DE STOCK
        variantes_sin_stock = errores_stock_items(
            (item.variante, item.color_nombre, item.cantidad) for item in items_del_carrito
        )
        if variantes_sin_stock:
            messages.error(request, "No hay stock suficiente para los siguientes productos:\n" + "\n".join(variantes_sin_stock))
            return redirect("pedidos:checkout")

        # Creamos el pedido oficial
        pedido = Pedido.objects.create(
            cliente=cliente,
            total=total_productos_con_descuento + costo_envio,
            costo_envio=costo_envio,
            opcion_flex=opcion_flex,
            codigo_descuento=cupon.codigo if cupon else None,
            descuento_porcentaje=cupon.descuento if cupon else 0,
            descuento_monto=descuento_monto,
            metodo_entrega=metodo,
            direccion=direccion,
            codigo_postal=direccion.codigo_postal if direccion else request.POST.get('codigo_postal'),
            localidad=direccion.ciudad if direccion else request.POST.get('localidad'),
            calle_numero=f'{direccion.calle} {direccion.numero}' if direccion else request.POST.get('calle_numero'),
            correo=request.POST.get('correo'),
            tipo_correo=request.POST.get('tipo_correo'),
            tarifa_correo_nombre=servicio_correo_nombre,
            sucursal_correo=request.POST.get('sucursal_correo'),
            sucursal_correo_id=request.POST.get('sucursal_correo_id'),
            tipo_venta='online',
            estado='pendiente',
            es_regalo=es_regalo,
        )
        crear_envio_pedido(pedido)

        # 3. Movemos los productos al pedido y bajamos el stock
        for item in items_del_carrito:
            PedidoItem.objects.create(
                pedido=pedido,
                variante=item.variante,
                color_nombre=item.color_nombre,
                cantidad=item.cantidad,
                precio_unitario=item.variante.precio,
                precio_total=item.cantidad * item.variante.precio
            )
            # Bajamos el stock del talle y color elegidos
            descontar_stock_variante(item.variante, item.cantidad, item.color_nombre)

        # 4. Limpieza final
        vaciar_carrito_completo(request, carrito)

        messages.success(request, f"¡Pedido #{pedido.id} realizado con éxito!")
        return redirect("pedidos:detalle_pedido", pedido_id=pedido.id)

    return redirect("pedidos:checkout")
    # pedidos/views.py

@login_required
@require_POST
def eliminar_item_carrito(request, variante_id):
    from carritos.utils import _make_cart_item_key, _parse_cart_item_key

    carrito = get_or_create_cart(request)
    cart_key = request.POST.get("cart_key") or str(variante_id)
    destino = url_segura(
        request,
        request.POST.get("next") or request.META.get('HTTP_REFERER'),
        reverse('pedidos:checkout'),
    )
    if carrito is None:
        return redirect('home:home')
    variante_id_int, _color_token = _parse_cart_item_key(cart_key)
    if not variante_id_int:
        variante_id_int = int(variante_id)

    # Buscar item: por su id si viene (identifica la línea exacta aunque el talle esté en
    # varios colores); si no, comparando cart_key generada con la recibida
    item_a_eliminar = None
    item_id = request.POST.get('item_id')
    if item_id:
        item_a_eliminar = carrito.items.filter(id=item_id).first()
    for item_db in ([] if item_a_eliminar else carrito.items.filter(variante_id=variante_id_int)):
        item_key = _make_cart_item_key(item_db.variante.id, item_db.color_nombre, item_db.color_hex)
        if item_key == cart_key:
            item_a_eliminar = item_db
            break

    # Fallback: si no encontró por id ni por cart_key exacto, eliminar el primero de esa variante
    if item_a_eliminar is None and not item_id:
        item_a_eliminar = carrito.items.filter(variante_id=variante_id_int).first()

    if item_a_eliminar:
        item_a_eliminar.delete()
        messages.success(request, "Producto quitado del carrito.")

    # Sincronizar la sesión
    sincronizar_sesion_carrito(request.session, carrito)

    if not carrito.items.exists():
        messages.info(request, "No quedan productos en tu carrito.")

    return redirect(destino)
sdk = mercadopago.SDK(settings.MERCADO_PAGO_ACCESS_TOKEN)


def decimal_mp(valor, defecto='0.00'):
    if valor is None or valor == '':
        return Decimal(defecto)
    return monto_decimal(Decimal(str(valor)))


def obtener_id_pago_mercado_pago(request):
    return (
        request.GET.get('payment_id')
        or request.GET.get('collection_id')
        or request.GET.get('id')
    )


def obtener_detalle_pago_mercado_pago(payment_id):
    if not payment_id:
        return {}

    try:
        respuesta = sdk.payment().get(payment_id)
    except Exception:
        return {}

    if respuesta.get('status') != 200:
        return {}

    return respuesta.get('response') or {}


def resumen_pago_mercado_pago(request):
    payment_id = obtener_id_pago_mercado_pago(request)
    detalle_pago = obtener_detalle_pago_mercado_pago(payment_id)
    cuotas = int(detalle_pago.get('installments') or 1) if detalle_pago else 1

    return {
        'payment_id': str(payment_id or ''),
        'cuotas': cuotas,
        'detalle': detalle_pago,
        **desglose_pago_mercado_pago(detalle_pago),
    }


@login_required
@require_POST
def validar_codigo_descuento(request):
    carrito = get_or_create_cart(request)
    items = carrito.items.all()
    subtotal = sum(item.subtotal for item in items)

    if subtotal <= 0:
        return JsonResponse({'success': False, 'error': 'El carrito esta vacio.'}, status=400)

    codigo = request.POST.get('codigo_descuento', '')
    cupon, descuento_monto = calcular_descuento_cupon(subtotal, codigo)

    if not cupon:
        request.session.pop('codigo_descuento', None)
        request.session.modified = True
        _, motivo = buscar_cupon(codigo)
        return JsonResponse({'success': False, 'error': motivo or 'Ingresá un código de descuento.'}, status=404)

    request.session['codigo_descuento'] = cupon.codigo
    request.session.modified = True

    return JsonResponse({
        'success': True,
        'codigo': cupon.codigo,
        'nombre': cupon.nombre,
        'porcentaje': cupon.descuento,
        'descuento': float(descuento_monto),
        'subtotal_con_descuento': float(subtotal - descuento_monto),
    })


@login_required
@require_POST
def quitar_codigo_descuento(request):
    """Quita el codigo de descuento almacenado en sesión y devuelve totales actualizados."""
    try:
        carrito = get_or_create_cart(request)
        items = carrito.items.all()
        subtotal = sum(item.subtotal for item in items)

        # Remover datos de descuento de sesión
        request.session.pop('codigo_descuento', None)
        request.session.pop('descuento_monto', None)
        request.session.modified = True

        return JsonResponse({
            'success': True,
            'codigo': '',
            'descuento': 0,
            'subtotal': float(subtotal),
            'subtotal_con_descuento': float(subtotal),
        })
    except Exception as e:
        return JsonResponse({'success': False, 'error': f'Error al quitar descuento: {str(e)}'}, status=400)


@login_required
@require_POST
def cotizar_correo_argentino_checkout(request):
    cliente, _ = Cliente.objects.get_or_create(user=request.user)
    carrito = get_or_create_cart(request)
    items = carrito.items.all().select_related('variante__producto')
    tipo_entrega = request.POST.get('tipo_correo') or 'domicilio'
    codigo_postal = request.POST.get('codigo_postal', '').strip()

    if tipo_entrega == 'domicilio':
        direccion = Direccion.objects.filter(
            id=request.POST.get('direccion_correo_id'),
            cliente=cliente
        ).first()
        if not direccion:
            return JsonResponse({'success': False, 'error': 'Seleccioná una dirección.'}, status=400)
        codigo_postal = direccion.codigo_postal

    if not codigo_postal:
        return JsonResponse({'success': False, 'error': 'Indica un codigo postal.'}, status=400)

    # Extraer solo los 4 digitos del codigo postal (ej: "B1900AVW" -> "1900")
    codigo_postal = normalizar_codigo_postal(codigo_postal)

    # Dentro del try: si falta configurar un paquete se responde el error (no un 500)
    paquete = None
    try:
        paquete = calcular_paquete_envio(items)
        servicios = cotizar_correo_argentino(codigo_postal, tipo_entrega, items)
    except ErrorEnvio as error:
        # Sin cotización válida no queda en la sesión un precio anterior
        request.session.pop('correo_cotizacion', None)
        return JsonResponse({
            'success': False,
            'error': str(error),
            'debug': {
                'codigo_postal': codigo_postal,
                'tipo_entrega': tipo_entrega,
                'items_count': items.count() if hasattr(items, 'count') else len(items),
                'paquete': paquete,
            }
        }, status=400)

    # Se conserva el servicio que la clienta ya había elegido si sigue disponible; si no, el más barato
    preferido = (
        request.POST.get('servicio_correo')
        or (request.session.get('correo_cotizacion') or {}).get('servicio')
        or ''
    ).strip().upper()
    disponibles = [servicio['codigo'] for servicio in servicios]
    elegido = elegir_servicio_correo(servicios, preferido if preferido in disponibles else None)
    guardar_cotizacion_correo(request, codigo_postal, tipo_entrega, paquete, servicios, elegido)

    return JsonResponse({
        'success': True,
        'importe': float(elegido['precio']),
        'codigo_postal': codigo_postal,
        'paquete': paquete,
        'servicios': [
            {
                'codigo': servicio['codigo'],
                'nombre': servicio['nombre'],
                'precio': str(servicio['precio']),
                'plazo': servicio['plazo'],
            }
            for servicio in servicios
        ],
        'servicio_seleccionado': elegido['codigo'],
    })


_cache_sucursales = {'data': None, 'timestamp': 0}

@login_required
def buscar_sucursales_correo(request):
    from pedidos.servicios_envio import buscar_sucursales_paqar
    import time

    busqueda = request.GET.get('busqueda', '').strip().lower()
    todas = request.GET.get('todas', '').strip()
    codigo_postal = request.GET.get('codigo_postal', '').strip()
    localidad = request.GET.get('localidad', '').strip()

    try:
        # Usar caché de 10 minutos para no llamar a la API cada vez
        ahora = time.time()
        if _cache_sucursales['data'] is None or (ahora - _cache_sucursales['timestamp']) > 600:
            _cache_sucursales['data'] = buscar_sucursales_paqar()
            _cache_sucursales['timestamp'] = ahora

        todas_sucursales = _cache_sucursales['data']

        # Si hay búsqueda, filtrar por nombre o ciudad
        if busqueda:
            sucursales = [
                s for s in todas_sucursales
                if busqueda in s.get('nombre', '').lower()
                or busqueda in s.get('ciudad', '').lower()
                or busqueda in s.get('provincia', '').lower()
                or busqueda in s.get('codigo_postal', '').lower()
            ]
        elif todas == '1':
            sucursales = todas_sucursales
        elif codigo_postal or localidad:
            sucursales = [
                s for s in todas_sucursales
                if (codigo_postal and codigo_postal in s.get('codigo_postal', ''))
                or (localidad and localidad.lower() in s.get('ciudad', '').lower())
            ]
        else:
            return JsonResponse({'success': False, 'error': 'Indica un termino de busqueda.'}, status=400)

    except Exception as e:
        return JsonResponse({'success': False, 'error': str(e)}, status=400)

    # Si pide todas, devolver todas. Si es búsqueda, limitar a 100
    if todas == '1':
        resultado = sucursales
    else:
        resultado = sucursales[:100]

    return JsonResponse({
        'success': True,
        'sucursales': resultado,
        'count': len(resultado),
    })


@login_required
@require_POST
def crear_pago(request):
    """Un solo pedido por carrito aunque lleguen dos "Confirmar" a la vez (doble envío con red
    lenta, dos pestañas): el segundo espera o se corta y no encuentra nada que comprar.
    - cache.add: bloqueo entre hilos del mismo proceso.
    - select_for_update: bloqueo de la fila del carrito en la base (PostgreSQL)."""
    from django.core.cache import cache

    carrito = get_or_create_cart(request)
    if carrito is None or not carrito.cliente_id:
        return redirect('pedidos:checkout')
    clave_bloqueo = f'crear_pago_carrito_{carrito.pk}'
    if not cache.add(clave_bloqueo, 1, timeout=120):
        messages.info(request, 'Tu pedido ya se está procesando. Revisalo en Mis pedidos.')
        return redirect('pedidos:mis_pedidos')
    try:
        with transaction.atomic():
            # Orden global consistente con get_or_create_cart() y vincular_carrito_con_usuario():
            # Cliente(pk) -> Carrito(pk) -> Pedido -> Variante -> VarianteColor -> Producto.
            cliente_bloqueado = (
                Cliente.objects.select_for_update()
                .filter(pk=carrito.cliente_id, user_id=request.user.pk)
                .first()
            )
            carrito_bloqueado = (
                Carrito.objects.select_for_update()
                .filter(pk=carrito.pk, cliente_id=cliente_bloqueado.pk, activo=True)
                .first()
                if cliente_bloqueado is not None
                else None
            )
            if carrito_bloqueado is None:
                messages.error(request, 'Tu carrito está vacío.')
                return redirect('pedidos:checkout')
            return _crear_pago(request, carrito=carrito_bloqueado)
    finally:
        cache.delete(clave_bloqueo)


def _crear_pago(request, carrito=None):

    if carrito is None:
        carrito = get_or_create_cart(request)
        if carrito is None:
            return redirect('pedidos:checkout')
    else:
        vaciar_carrito_si_vencio(request, carrito)
    # Antes de validar el stock: liberar las reservas vencidas y el intento anterior de pagar con
    # Mercado Pago de esta clienta (este checkout lo reemplaza), así no se bloquea con sus propias unidades
    vencer_reservas()
    liberar_reservas_mercado_pago(Cliente.objects.get_or_create(user=request.user)[0])
    refrescar_precios_carrito(carrito)
    if quitar_items_no_disponibles(request, carrito):
        return redirect('pedidos:checkout')

    # Traer items del carrito
    items = carrito.items.all().select_related(
        'variante__producto',
        'variante__talle'
    )

    # Verificar si el carrito está vacío
    if not items.exists():
        messages.error(request, 'Tu carrito está vacío.')
        return redirect('pedidos:checkout')

    # VALIDAR STOCK (por color cuando el talle tiene stock por color)
    variantes_sin_stock = errores_stock_items(
        (item.variante, item.color_nombre, item.cantidad) for item in items
    )

    # Si hay productos sin stock
    if variantes_sin_stock:

        messages.error(
            request,
            "No hay stock suficiente para:\n" +
            "\n".join(variantes_sin_stock)
        )

        return redirect('pedidos:checkout')

    subtotal_productos = sum(item.subtotal for item in items)
    codigo_descuento = request.POST.get('codigo_descuento') or request.session.get('codigo_descuento')
    cupon, descuento_monto = calcular_descuento_cupon(subtotal_productos, codigo_descuento)
    if codigo_descuento and not cupon:
        _, motivo = buscar_cupon(codigo_descuento)
        request.session.pop('codigo_descuento', None)
        request.session.modified = True
        messages.error(request, f'El código {codigo_descuento.strip().upper()} ya no se puede usar: {motivo} Revisá el total antes de pagar.')
        return redirect('pedidos:checkout')
    factor_descuento = (
        max(Decimal('0'), Decimal('1') - (Decimal(cupon.descuento) / Decimal(100)))
        if cupon
        else Decimal('1')
    )

    request.session['codigo_descuento'] = cupon.codigo if cupon else ''
    request.session['descuento_monto'] = str(descuento_monto)
    request.session.modified = True

    # ARMAR PRODUCTOS PARA MP
    productos = []

    for item in items:
        precio_mp = monto_decimal(Decimal(item.precio_unitario) * factor_descuento)

        productos.append({
            "title": item.variante.producto.nombre,
            "quantity": item.cantidad,
            "currency_id": "ARS",
            "unit_price": float(precio_mp)
        })
    request.session['metodo_entrega'] = request.POST.get(
        'metodo_entrega',
        'local'
    )
    metodo_pago = request.POST.get('metodo_pago', 'mercado_pago')
    request.session['metodo_pago'] = metodo_pago

    configuracion_pago = ConfiguracionPago.actual()

    if metodo_pago not in ['mercado_pago', 'mercado_pago_qr', 'efectivo', 'transferencia']:
        messages.error(request, 'Selecciona un metodo de pago valido.')
        return redirect('pedidos:checkout')

    if metodo_pago == 'efectivo' and request.session['metodo_entrega'] != 'local':
        messages.error(request, 'El pago en efectivo solo esta disponible para retiro en el local.')
        return redirect('pedidos:checkout')

    if metodo_pago == 'mercado_pago' and not configuracion_pago.mercado_pago_activo:
        messages.error(request, 'Mercado Pago no esta disponible en este momento.')
        return redirect('pedidos:checkout')

    if metodo_pago == 'transferencia' and not configuracion_pago.transferencia_activa:
        messages.error(request, 'La transferencia bancaria no esta disponible en este momento.')
        return redirect('pedidos:checkout')

    request.session['codigo_postal'] = request.POST.get(
        'codigo_postal'
    )

    request.session['localidad'] = request.POST.get(
        'localidad'
    )

    request.session['calle_numero'] = request.POST.get(
        'calle_numero'
    )
    request.session['direccion_id'] = request.POST.get('direccion_id')
    request.session['direccion_correo_id'] = request.POST.get('direccion_correo_id')
    request.session['correo'] = request.POST.get('correo')
    request.session['tipo_correo'] = request.POST.get('tipo_correo')
    request.session['sucursal_correo'] = request.POST.get('sucursal_correo')
    request.session['sucursal_correo_id'] = request.POST.get('sucursal_correo_id')
    request.session['codigo_postal_sucursal'] = request.POST.get('codigo_postal_sucursal')
    request.session['es_regalo'] = request.POST.get('es_regalo') == '1'

    configuracion_envio = ConfiguracionEnvio.actual()
    cliente, _ = Cliente.objects.get_or_create(user=request.user)
    direccion_flex = None
    direccion_correo = None

    opcion_flex = None
    request.session['opcion_flex_id'] = None
    hay_opciones_flex = OpcionEnvioFlex.objects.filter(activo=True).exists()

    if request.session['metodo_entrega'] == 'flex' and hay_opciones_flex:
        opcion_flex = OpcionEnvioFlex.objects.filter(
            id=request.POST.get('opcion_flex_id') or None,
            activo=True
        ).first()
        if not opcion_flex:
            messages.error(request, 'Elegí una opción de Envío Flex.')
            return redirect('pedidos:checkout')
        request.session['opcion_flex_id'] = opcion_flex.id
    elif request.session['metodo_entrega'] == 'flex' and not configuracion_envio.flex_activo:
        messages.error(request, 'El Envio Flex no esta disponible en este momento.')
        return redirect('pedidos:checkout')

    if request.session['metodo_entrega'] == 'correo' and not configuracion_envio.correo_activo:
        messages.error(request, 'El envio por correo no esta disponible en este momento.')
        return redirect('pedidos:checkout')

    if request.session['metodo_entrega'] == 'flex':
        direccion_flex = Direccion.objects.filter(
            id=request.session.get('direccion_id'),
            cliente=cliente
        ).first()
        if not direccion_flex:
            messages.error(request, 'Seleccioná una dirección para el envío Flex.')
            return redirect('pedidos:checkout')
        if opcion_flex:
            if not opcion_flex.incluye_direccion(direccion_flex):
                messages.error(request, f'La dirección seleccionada no está dentro de las zonas de {opcion_flex.nombre}.')
                return redirect('pedidos:checkout')
        elif not direccion_en_zona_flex(direccion_flex, configuracion_envio.zonas_flex_lista):
            messages.error(request, 'La dirección seleccionada no está dentro de las zonas de Envío Flex.')
            return redirect('pedidos:checkout')

    if request.session['metodo_entrega'] == 'correo':
        if request.session.get('correo') != 'correo_argentino':
            messages.error(request, 'Selecciona Correo Argentino.')
            return redirect('pedidos:checkout')
        if request.session.get('tipo_correo') not in ['domicilio', 'sucursal']:
            messages.error(request, 'Selecciona el tipo de entrega por correo.')
            return redirect('pedidos:checkout')
        if request.session.get('tipo_correo') == 'domicilio':
            direccion_correo = Direccion.objects.filter(
                id=request.session.get('direccion_correo_id'),
                cliente=cliente
            ).first()
            if not direccion_correo:
                messages.error(request, 'Selecciona una direccion para el envio por correo.')
                return redirect('pedidos:checkout')
        else:
            if not request.session.get('sucursal_correo'):
                messages.error(request, 'Indica la sucursal para retirar el envio.')
                return redirect('pedidos:checkout')
            if request.session.get('correo') == 'correo_argentino' and not request.session.get('codigo_postal_sucursal'):
                messages.error(request, 'Indica el codigo postal para cotizar Correo Argentino.')
                return redirect('pedidos:checkout')

    costo_envio = costo_envio_checkout(request.session['metodo_entrega'], configuracion_envio)
    if opcion_flex:
        costo_envio = opcion_flex.costo_actual
    # Nombre del servicio de Correo Argentino (Clásico/Expreso) según la cotización del servidor
    servicio_correo_nombre = None
    if request.session['metodo_entrega'] == 'correo' and request.session.get('correo') == 'correo_argentino':
        codigo_postal_cotizacion = (
            direccion_correo.codigo_postal
            if direccion_correo
            else request.session.get('codigo_postal_sucursal')
        )
        try:
            costo_envio, servicio_correo_nombre = costo_correo_argentino_desde_sesion(
                request,
                codigo_postal_cotizacion,
                request.session.get('tipo_correo') or 'domicilio',
                items,
                request.POST.get('servicio_correo'),
            )
        except ErrorEnvio as error:
            messages.error(request, str(error))
            return redirect('pedidos:checkout')
        request.session['correo_costo_final'] = str(costo_envio)
        request.session['correo_servicio_final'] = servicio_correo_nombre
        request.session.modified = True

    if costo_envio > 0:
        titulo_envio = 'Envio Flex' if request.session['metodo_entrega'] == 'flex' else 'Envio por correo'
        productos.append({
            "title": titulo_envio,
            "quantity": 1,
            "currency_id": "ARS",
            "unit_price": float(costo_envio)
        })

    totales_pago = calcular_totales(
        subtotal_productos, costo_envio,
        porcentaje_pago(configuracion_pago, metodo_pago), descuento_monto,
    )
    total_pedido = totales_pago['total']
    # Las líneas enviadas a la integración deben sumar exactamente el total persistido.
    # Un cupón con centavos puede producir diferencias al redondear por unidad.
    if metodo_pago in ('mercado_pago', 'mercado_pago_qr'):
        try:
            productos = items_preferencia(productos, total_pedido)
        except ValueError as error:
            messages.error(request, str(error))
            return redirect('pedidos:checkout')
    direccion_pedido = direccion_flex or direccion_correo

    def crear_pedido_pendiente(metodo):
        """Crea el pedido pendiente con sus ítems (sin tocar el stock todavía)."""
        pedido = Pedido.objects.create(
            cliente=cliente,
            total=total_pedido,
            descuento_pago_porcentaje=totales_pago['porcentaje'],
            descuento_pago_monto=totales_pago['descuento'],
            costo_envio=costo_envio,
            opcion_flex=opcion_flex,
            codigo_descuento=cupon.codigo if cupon else None,
            descuento_porcentaje=cupon.descuento if cupon else 0,
            descuento_monto=descuento_monto,
            metodo_entrega=request.session['metodo_entrega'],
            direccion=direccion_pedido,
            codigo_postal=direccion_pedido.codigo_postal if direccion_pedido else None,
            localidad=direccion_pedido.ciudad if direccion_pedido else None,
            calle_numero=f'{direccion_pedido.calle} {direccion_pedido.numero}' if direccion_pedido else None,
            correo=request.session.get('correo'),
            tipo_correo=request.session.get('tipo_correo'),
            tarifa_correo_nombre=servicio_correo_nombre,
            sucursal_correo=request.session.get('sucursal_correo'),
            sucursal_correo_id=request.session.get('sucursal_correo_id'),
            metodo_pago=metodo,
            monto_pagado=Decimal('0.00'),
            deuda=total_pedido,
            tipo_venta='online',
            estado='pendiente',
            es_regalo=request.session['es_regalo'],
        )
        crear_envio_pedido(pedido)
        for item in items:
            PedidoItem.objects.create(
                pedido=pedido,
                variante=item.variante,
                color_nombre=item.color_nombre,
                cantidad=item.cantidad,
                precio_unitario=item.precio_unitario,
                precio_total=item.subtotal
            )
        return pedido

    if metodo_pago in ['efectivo', 'mercado_pago_qr', 'transferencia']:
        qr_pago = None
        if metodo_pago == 'mercado_pago_qr':
            try:
                qr_pago = crear_qr_link_pago_mercado_pago(
                    productos,
                    f"pedido_qr_{uuid.uuid4().hex[:16]}"
                )
            except (ValueError, ErrorPreferenciaMercadoPago):
                messages.error(
                    request,
                    "No pudimos generar el QR de Mercado Pago. Probá de nuevo en unos minutos o elegí transferencia."
                )
                return redirect('pedidos:checkout')

        try:
            with transaction.atomic():
                pedido = crear_pedido_pendiente(metodo_pago)
                # Las unidades se reservan ya (no cuando el admin acepta el pago): si otra clienta
                # compró la última mientras tanto, no se crea el pedido. Si no se paga, vence solo.
                descontar_stock_pedido(pedido)
        except ValueError as error:
            messages.error(request, f'No hay stock suficiente: {error}')
            return redirect('pedidos:checkout')
        if cupon:
            cupon.registrar_uso()

        enviar_email_confirmacion_pedido(pedido)

        if metodo_pago == 'mercado_pago_qr':
            vaciar_carrito_completo(request, carrito)
            return render(request, 'pedidos/pago_qr_pendiente.html', {
                'pedido': pedido,
                'qr_image_url': qr_pago['qr_image'],
                'payment_url': qr_pago['payment_url'],
                'whatsapp_url': whatsapp_comprobante_url(pedido),
                'whatsapp_numero': whatsapp_numero_visible(),
            })

        if metodo_pago == 'transferencia':
            vaciar_carrito_completo(request, carrito)
            # Redirect (no render): la pantalla con los datos se puede volver a abrir y recargar
            return redirect('pedidos:pago_transferencia', pedido_id=pedido.id)

        vaciar_carrito_completo(request, carrito)
        messages.success(request, f'Pedido #{pedido.id} creado para pagar en efectivo al retirar.')
        return redirect('pedidos:mis_pedidos')

    cuotas_activas = list(
        configuracion_pago.planes_cuotas.filter(activo=True).values_list('cuotas', flat=True)
    )
    max_cuotas = max(cuotas_activas) if cuotas_activas else 1

    # MERCADO PAGO: el pedido se crea pendiente con sus unidades reservadas antes de ir a pagar, así
    # nadie más compra esas unidades mientras la clienta paga. El link de pago vence junto con la
    # reserva; pago_exitoso confirma este mismo pedido y, si no se paga, vence solo.
    try:
        site_url = base_url()
    except ValueError:
        logger.error('SITE_URL inválida para el checkout de Mercado Pago.')
        messages.error(request, 'No pudimos iniciar el pago. Contactanos o elegí transferencia.')
        return redirect('pedidos:checkout')
    desde = timezone.localtime()
    hasta = desde + plazo_reserva_mercado_pago()
    try:
        with transaction.atomic():
            pedido = crear_pedido_pendiente('mercado_pago')
            referencia_mp = f"pedido_{pedido.id}_{uuid.uuid4().hex[:12]}"
            pedido.mercado_pago_referencia = referencia_mp
            pedido.save(update_fields=['mercado_pago_referencia'])
            preference_data = {
                "items": productos,
                "external_reference": referencia_mp,
                "back_urls": {
                    "success": f"{site_url}/pedidos/pago-exitoso/",
                    "failure": f"{site_url}/",
                    "pending": f"{site_url}/"
                },
                "auto_return": "approved",
                "expires": True,
                "expiration_date_from": desde.isoformat(timespec='milliseconds'),
                "expiration_date_to": hasta.isoformat(timespec='milliseconds'),
                "payment_methods": {
                    "installments": max_cuotas,
                    "excluded_payment_types": [
                        {"id": "ticket"},
                        {"id": "atm"},
                        {"id": "bank_transfer"}
                    ]
                }
            }
            if getattr(settings, 'MERCADO_PAGO_WEBHOOK_SECRET', ''):
                preference_data['notification_url'] = site_url + reverse('pedidos:mercado_pago_webhook')
            preference_response = crear_preferencia_mp(preference_data)

            # VALIDAR RESPUESTA (si falla, no queda pedido ni reserva)
            if preference_response.get("status") != 201:
                mp_error = preference_response.get("response", {})
                detalle = mp_error.get("message") or mp_error.get("error") or str(mp_error)
                logger.warning("Mercado Pago rechazó la preferencia del checkout: %s", detalle)
                raise ErrorPreferenciaMercadoPago(
                    "No pudimos conectar con Mercado Pago. Probá de nuevo en unos minutos o elegí transferencia."
                )
            init_point = preference_response.get("response", {}).get("init_point")
            if not init_point:
                raise ErrorPreferenciaMercadoPago("MercadoPago no devolvió el link de pago.")

            descontar_stock_pedido(pedido)
    except ValueError as error:
        messages.error(request, f'No hay stock suficiente: {error}')
        return redirect('pedidos:checkout')
    except ErrorPreferenciaMercadoPago as error:
        messages.error(request, str(error))
        return redirect('pedidos:checkout')

    request.session['mp_external_reference'] = referencia_mp
    request.session.modified = True
    return redirect(init_point)
@login_required
def pago_exitoso(request):
    """Retorno de Mercado Pago con el pago aprobado. El pago se verifica siempre con la API de
    Mercado Pago (no con los datos de la URL). Los links creados desde la reserva de stock
    (referencia pedido_<id>_...) confirman ese pedido; los anteriores (carrito_...) crean el pedido
    desde el carrito como antes."""
    mercado_pago = resumen_pago_mercado_pago(request)
    pedido_id = pedido_id_de_referencia((mercado_pago['detalle'] or {}).get('external_reference'))
    if pedido_id is None:
        return _pago_exitoso_desde_carrito(request, mercado_pago)
    return _confirmar_pago_reservado(request, mercado_pago, pedido_id)


@csrf_exempt
@require_POST
def mercado_pago_webhook(request):
    """Servidor a servidor: autenticado con HMAC, nunca con una sesión del navegador."""
    if not getattr(settings, 'MERCADO_PAGO_WEBHOOK_SECRET', ''):
        return JsonResponse({'error': 'not_configured'}, status=503)
    if not firma_valida(request):
        return JsonResponse({'error': 'invalid_signature'}, status=401)
    if request.GET.get('type') != 'payment':
        return JsonResponse({'received': True})
    payment_id = request.GET['data.id']
    if not payment_id.isascii() or not payment_id.isdigit():
        return JsonResponse({'error': 'invalid_payment_id'}, status=400)
    detalle = obtener_detalle_pago_mercado_pago(payment_id)
    if not detalle:
        # No confirmar recepción si la API falló: Mercado Pago debe reintentar.
        return JsonResponse({'error': 'payment_lookup_failed'}, status=503)
    if str(detalle.get('id')) != payment_id:
        return JsonResponse({'error': 'payment_id_mismatch'}, status=400)
    if detalle.get('status') != 'approved':
        # Reembolsos/contracargos requieren intervención: no revierte ventas o stock solo.
        logger.info('Notificación MP %s con estado %s; sin cambio automático.', payment_id, detalle.get('status'))
        return JsonResponse({'received': True})
    pedido_id = pedido_id_de_referencia(detalle.get('external_reference'))
    if pedido_id is None:
        logger.warning('Pago MP %s con referencia anterior o QR; requiere conciliación manual.', payment_id)
        return JsonResponse({'received': True})
    mercado_pago = {'payment_id': payment_id, 'detalle': detalle,
                    'cuotas': int(detalle.get('installments') or 1),
                    **desglose_pago_mercado_pago(detalle)}
    try:
        pedido, aviso, nuevo = registrar_pago_reservado(mercado_pago, pedido_id)
    except ValueError as error:
        logger.error('Pago MP %s no aplicado al pedido %s: %s', payment_id, pedido_id, error)
        return JsonResponse({'error': 'payment_mismatch'}, status=422)
    if nuevo:
        transaction.on_commit(lambda: enviar_emails_pago_mercado_pago(pedido, aviso))
    return JsonResponse({'received': True})


def pedido_id_de_referencia(referencia):
    """Id del pedido de una referencia de Mercado Pago 'pedido_<id>_<código>', o None."""
    coincidencia = re.fullmatch(r'pedido_(\d+)_[0-9a-f]+', referencia or '')
    return int(coincidencia.group(1)) if coincidencia else None


def registrar_pago_reservado(mercado_pago, pedido_id, cliente_id=None):
    """Entrada común a webhook y retorno; valida y bloquea antes de cambiar stock o pago."""
    detalle_pago = mercado_pago['detalle']
    payment_id = mercado_pago['payment_id']
    aviso_admin = ''
    with transaction.atomic():
        pedido = Pedido.objects.select_for_update().filter(pk=pedido_id).first()
        if not pedido or (cliente_id is not None and pedido.cliente_id != cliente_id):
            raise ValueError('El pago informado no corresponde a esta compra.')
        referencia = detalle_pago.get('external_reference')
        if pedido.metodo_pago != 'mercado_pago' or (
            pedido.mercado_pago_referencia and referencia != pedido.mercado_pago_referencia
        ):
            raise ValueError('El pago informado no corresponde a esta compra.')
        if not pedido.mercado_pago_referencia and cliente_id is None:
            raise ValueError('Referencia anterior sin asociación persistida; requiere revisión manual.')
        if not payment_id or detalle_pago.get('status') != 'approved':
            raise ValueError('Mercado Pago todavía no aprobó tu pago.')
        try:
            importe = Decimal(str(detalle_pago.get('transaction_amount')))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError('El monto pagado no es válido.')
        if not importe.is_finite() or importe != pedido.total or detalle_pago.get('currency_id') != 'ARS':
            raise ValueError('El monto o la moneda no coinciden con tu compra.')
        pago_registrado = Pago.objects.filter(mercado_pago_payment_id=payment_id).first()
        if pago_registrado:
            if pago_registrado.pedido_id != pedido.pk:
                raise ValueError('Este pago ya está asociado a otro pedido.')
            return pedido, '', False
        if Pago.objects.filter(pedido=pedido).exists():
            raise ValueError('El pedido ya tiene otro pago registrado; requiere revisión manual.')

        estado_anterior = pedido.estado
        if estado_anterior in ('pendiente', 'vencido'):
            # Pendiente: las unidades ya están reservadas (no se descuenta de nuevo).
            # Vencido: la reserva venció antes de que llegara el pago; se vuelve a reservar si hay stock.
            try:
                descontar_stock_pedido(pedido)
                pedido.estado = 'aceptado'
            except ValueError as error:
                aviso_admin = (
                    f'ATENCIÓN: el pago llegó con el pedido vencido y ya no hay stock. Hay que reintegrar '
                    f'el pago o resolverlo con la clienta. {error}'
                )
        elif estado_anterior in ('cancelado', 'rechazado'):
            aviso_admin = (
                f'ATENCIÓN: llegó un pago aprobado para un pedido {pedido.get_estado_display().lower()}. '
                'Hay que reintegrarlo o reactivar el pedido.'
            )

        if pedido.estado != 'vencido' and not aviso_admin:
            pedido.monto_pagado = pedido.total
            pedido.deuda = Decimal('0.00')
        pedido.metodo_pago = 'mercado_pago'
        pedido.save()

        Pago.objects.create(
            pedido=pedido,
            metodo='Mercado Pago',
            monto=pedido.total,
            mercado_pago_payment_id=payment_id,
            cuotas=mercado_pago['cuotas'],
            # Importes de la API; lo que no informa queda vacío (desconocido), no se calcula a mano
            **campos_costos_pago(mercado_pago),
            detalle_mercado_pago=detalle_pago,
        )
        if pedido.estado == 'aceptado' and estado_anterior != 'aceptado' and pedido.codigo_descuento:
            cupon, _ = buscar_cupon(pedido.codigo_descuento)
            if cupon:
                cupon.registrar_uso()

    if aviso_admin:
        logger.error('Pago de Mercado Pago %s para el pedido %s: %s', payment_id, pedido.id, aviso_admin)
    return pedido, aviso_admin, True



def _confirmar_pago_reservado(request, mercado_pago, pedido_id):
    cliente, _ = Cliente.objects.get_or_create(user=request.user)
    try:
        pedido, aviso_admin, nuevo = registrar_pago_reservado(mercado_pago, pedido_id, cliente.pk)
    except ValueError as error:
        messages.error(request, f'{error} Tu pedido no fue confirmado. Si el dinero se debitó, escribinos por WhatsApp con el comprobante.')
        return redirect('pedidos:checkout')
    if nuevo:
        transaction.on_commit(lambda: enviar_emails_pago_mercado_pago(pedido, aviso_admin))
    referencia_sesion = request.session.pop('mp_external_reference', None)
    carrito = Carrito.objects.filter(cliente=cliente, activo=True).first()
    # El webhook puede confirmar antes de volver del proveedor. No borrar un
    # carrito que la clienta ya cambió o empezó después de esa compra.
    if carrito and (nuevo or referencia_sesion == mercado_pago['detalle'].get('external_reference')):
        lineas_carrito = sorted((vid, color or '', cantidad) for vid, color, cantidad in
                                carrito.items.values_list('variante_id', 'color_nombre', 'cantidad'))
        lineas_pedido = sorted((vid, color or '', cantidad) for vid, color, cantidad in
                               pedido.items.values_list('variante_id', 'color_nombre', 'cantidad'))
        if lineas_carrito == lineas_pedido:
            vaciar_carrito_completo(request, carrito)
    if not nuevo:
        messages.info(request, f'Tu pago ya estaba registrado. Pedido #{pedido.pk}.')
    elif aviso_admin:
        messages.warning(
            request,
            f'Recibimos tu pago del pedido #{pedido.id}, pero las unidades ya no están disponibles. '
            'Te vamos a contactar para resolverlo; también podés escribirnos por WhatsApp.'
        )
    else:
        messages.success(request, f"¡Tu pago fue realizado con éxito! Pedido #{pedido.id} confirmado.")
    return redirect('pedidos:estado_pedido', pedido_id=pedido.id)


def _pago_exitoso_desde_carrito(request, mercado_pago):
    """Links de pago creados antes de la reserva de stock (referencia carrito_...): el pedido se
    crea al volver con el pago aprobado, desde el carrito."""
    # Obtener/crear el carrito fuera de transaction.atomic() para que el bloqueo de Cliente
    # no opere sobre un ReadView previo en MySQL InnoDB REPEATABLE READ, y con
    # vaciar_vencido=False para no destruir un carrito vencido antes de confirmar un pago
    # que Mercado Pago ya aprobó (sin reactivar ni extender su vencimiento).
    carrito = get_or_create_cart(request, vaciar_vencido=False)
    if carrito is None or not carrito.cliente_id:
        messages.error(request, "No hay productos para procesar.")
        return redirect('pedidos:checkout')
    return _procesar_pago_exitoso_desde_carrito(request, mercado_pago, carrito)


@transaction.atomic
def _procesar_pago_exitoso_desde_carrito(request, mercado_pago, carrito):
    # Orden global consistente con vincular_carrito_con_usuario() y crear_pago():
    # Cliente(pk) -> Carrito(pk). Un retorno repetido de Mercado Pago espera y ve activo=False.
    cliente_bloqueado = (
        Cliente.objects.select_for_update()
        .filter(pk=carrito.cliente_id, user_id=request.user.pk)
        .first()
    )
    carrito = (
        Carrito.objects.select_for_update()
        .filter(pk=carrito.pk, cliente_id=cliente_bloqueado.pk, activo=True)
        .first()
        if cliente_bloqueado is not None
        else None
    )
    if carrito is None:
        messages.error(request, "No hay productos para procesar.")
        return redirect('pedidos:checkout')
    refrescar_precios_carrito(carrito)

    items = carrito.items.all().select_related(
        'variante__producto',
        'variante__talle'
    )

    if not items.exists():

        messages.error(
            request,
            "No hay productos para procesar."
        )

        return redirect('pedidos:checkout')

    cliente, _ = Cliente.objects.get_or_create(
        user=request.user
    )

    subtotal = sum(
        item.subtotal for item in items
    )
    cupon, descuento_monto = calcular_descuento_cupon(
        subtotal,
        request.session.get('codigo_descuento')
    )
    total_productos_con_descuento = subtotal - descuento_monto

    metodo_entrega = request.session.get(
        'metodo_entrega',
        'local'
    )

    configuracion_envio = ConfiguracionEnvio.actual()
    costo_envio = costo_envio_checkout(metodo_entrega, configuracion_envio)
    opcion_flex = None
    if metodo_entrega == 'flex' and request.session.get('opcion_flex_id'):
        opcion_flex = OpcionEnvioFlex.objects.filter(id=request.session.get('opcion_flex_id')).first()
        if opcion_flex:
            costo_envio = opcion_flex.costo_actual
    servicio_correo_nombre = None
    if metodo_entrega == 'correo' and request.session.get('correo') == 'correo_argentino':
        costo_envio = monto_decimal(Decimal(str(request.session.get('correo_costo_final') or '0')))
        # Mismo servicio que se cotizó junto con ese costo al ir a pagar
        servicio_correo_nombre = request.session.get('correo_servicio_final') or None
    direccion = None

    if metodo_entrega == 'flex':
        direccion = Direccion.objects.filter(
            id=request.session.get('direccion_id'),
            cliente=cliente
        ).first()
    elif metodo_entrega == 'correo':
        direccion = Direccion.objects.filter(
            id=request.session.get('direccion_correo_id'),
            cliente=cliente
        ).first()

    detalle_pago = mercado_pago['detalle']
    total_esperado = total_productos_con_descuento + costo_envio
    referencia_esperada = request.session.get('mp_external_reference')
    error_pago = None

    if not mercado_pago['payment_id'] or not detalle_pago:
        error_pago = 'No pudimos verificar tu pago con Mercado Pago.'
    elif detalle_pago.get('status') != 'approved':
        error_pago = 'Mercado Pago todavía no aprobó tu pago.'
    elif not referencia_esperada or detalle_pago.get('external_reference') != referencia_esperada:
        error_pago = 'El pago informado no corresponde a esta compra.'
    elif (detalle_pago.get('currency_id') != 'ARS' or
          decimal_mp(detalle_pago.get('transaction_amount')) != total_esperado):
        error_pago = 'El monto pagado no coincide con el total de tu compra.'
    elif Pago.objects.filter(mercado_pago_payment_id=mercado_pago['payment_id']).exists():
        error_pago = 'Este pago ya fue registrado.'

    if error_pago:
        messages.error(
            request,
            f'{error_pago} Tu pedido no fue confirmado. Si el dinero se debitó, '
            'escribinos por WhatsApp con el comprobante.'
        )
        return redirect('pedidos:checkout')

    request.session.pop('mp_external_reference', None)

    pedido = Pedido.objects.create(
        cliente=cliente,
        total=total_productos_con_descuento + costo_envio,
        costo_envio=costo_envio,
        opcion_flex=opcion_flex,
        codigo_descuento=cupon.codigo if cupon else None,
        descuento_porcentaje=cupon.descuento if cupon else 0,
        descuento_monto=descuento_monto,
        metodo_entrega=metodo_entrega,
        metodo_pago='mercado_pago',
        monto_pagado=total_productos_con_descuento + costo_envio,
        direccion=direccion,
        codigo_postal=direccion.codigo_postal if direccion else request.session.get('codigo_postal'),
        localidad=direccion.ciudad if direccion else request.session.get('localidad'),
        calle_numero=f'{direccion.calle} {direccion.numero}' if direccion else request.session.get('calle_numero'),
        correo=request.session.get('correo'),
        tipo_correo=request.session.get('tipo_correo'),
        tarifa_correo_nombre=servicio_correo_nombre,
        sucursal_correo=request.session.get('sucursal_correo'),
        sucursal_correo_id=request.session.get('sucursal_correo_id'),
        tipo_venta='online',
        estado='aceptado',
        es_regalo=bool(request.session.get('es_regalo')),
    )

    if cupon:
        cupon.registrar_uso()

    Pago.objects.create(
        pedido=pedido,
        metodo='Mercado Pago',
        monto=pedido.total,
        mercado_pago_payment_id=mercado_pago['payment_id'],
        cuotas=mercado_pago['cuotas'],
        **campos_costos_pago(mercado_pago),
        detalle_mercado_pago=mercado_pago['detalle'],
    )
    crear_envio_pedido(pedido)

    # CREAR ITEMS
    for item in items:

        PedidoItem.objects.create(
            pedido=pedido,
            variante=item.variante,
            color_nombre=item.color_nombre,
            cantidad=item.cantidad,
            precio_unitario=item.precio_unitario,
            precio_total=item.subtotal
        )

    # Descuento atómico (todo o nada). El pago ya está aprobado: si el stock no alcanza, el pedido
    # se registra igual sin descontar y se avisa al admin para reintegrar o resolverlo.
    aviso_admin = ''
    try:
        descontar_stock_pedido(pedido)
    except ValueError as error:
        aviso_admin = f'ATENCIÓN: no alcanzó el stock y no se descontó. {error}'
        logger.error('Pedido %s pagado con Mercado Pago sin stock suficiente: %s', pedido.id, error)

    enviar_emails_pago_mercado_pago(pedido, aviso_admin)

    # VACIAR CARRITO
    vaciar_carrito_completo(request, carrito)

    messages.success(
        request,
        f"¡Tu pago fue realizado con éxito! Pedido #{pedido.id} confirmado."
    )

    # Después de pagar se ve el pedido confirmado (antes volvía al checkout vacío)
    return redirect('pedidos:estado_pedido', pedido_id=pedido.id)


def enviar_emails_pago_mercado_pago(pedido, aviso_admin=''):
    """Mails de compra pagada a la clienta y al admin (con el aviso, si hay algo para revisar)."""
    items_pedido = pedido.items.select_related(
        'variante__producto',
        'variante__talle'
    ).prefetch_related(
        'variante__colores'
    )

    productos_texto = []
    productos_html = []

    for item in items_pedido:
        colores = item.color_nombre or ', '.join(
            color.nombre
            for color in item.variante.colores.all()
        )
        talle = item.variante.talle.nombre if item.variante.talle else 'Sin talle'
        detalle_color = f' - Color: {colores}' if colores else ''

        productos_texto.append(
            f'- {item.variante.producto.nombre} '
            f'(Talle: {talle}{detalle_color}) '
            f'x{item.cantidad} - {pesos(item.precio_total)}'
        )
        productos_html.append(
            '<tr>'
            f'<td style="padding:14px 0;border-bottom:1px solid #efe7dc;">'
            f'<strong style="color:#1f1712;">{escape(item.variante.producto.nombre)}</strong>'
            f'<div style="font-size:13px;color:#786b60;margin-top:4px;">'
            f'Talle {escape(talle)}{escape(detalle_color)}'
            f'</div>'
            f'</td>'
            f'<td align="center" style="padding:14px 12px;border-bottom:1px solid #efe7dc;color:#1f1712;">'
            f'{item.cantidad}'
            f'</td>'
            f'<td align="right" style="padding:14px 0;border-bottom:1px solid #efe7dc;color:#1f1712;font-weight:700;">'
            f'{pesos(item.precio_total)}'
            f'</td>'
            '</tr>'
        )

    nombre_cliente = pedido.cliente.user.first_name or pedido.cliente.user.username
    cliente_nombre_completo = (
        f'{pedido.cliente.user.first_name} {pedido.cliente.user.last_name}'
    ).strip() or pedido.cliente.user.username
    entrega_label = pedido.get_metodo_entrega_display()
    direccion_envio = 'Retiro en local'

    if pedido.metodo_entrega != 'local':
        direccion_envio = direccion_editada(pedido) or pedido.calle_numero or 'Direccion no informada'
        if pedido.localidad:
            direccion_envio += f', {pedido.localidad}'
        if pedido.codigo_postal:
            direccion_envio += f' ({pedido.codigo_postal})'
        if pedido.direccion and pedido.direccion.referencia:
            direccion_envio += f' - Ref: {pedido.direccion.referencia}'

    if pedido.metodo_entrega == 'correo':
        correo_info = ', '.join(
            dato for dato in [
                pedido.correo,
                pedido.tipo_correo,
                pedido.sucursal_correo
            ]
            if dato
        )
        if correo_info:
            direccion_envio += f' - {correo_info}'

    productos_html_markup = ''.join(productos_html)
    productos_texto_markup = chr(10).join(productos_texto)
    admin_email = getattr(settings, 'EMAIL_HOST_USER', None) or getattr(settings, 'DEFAULT_FROM_EMAIL', None)

    html_cliente = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#1f1712;padding:28px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:30px;letter-spacing:.04em;color:#d2ad3f;">IndiraGold</div>
                <div style="font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#eee3cf;margin-top:6px;">Pago aprobado</div>
              </td>
            </tr>
            <tr>
              <td style="padding:34px 34px 12px;">
                <p style="margin:0 0 8px;font-size:15px;color:#786b60;">Hola {escape(nombre_cliente)},</p>
                <h1 style="margin:0;font-family:Georgia,serif;font-size:30px;line-height:1.12;color:#6e0e2e;">Recibimos tu pago</h1>
                <p style="margin:14px 0 0;font-size:15px;line-height:1.6;color:#4e433b;">
                  Tu pedido <strong>#{pedido.id}</strong> fue registrado correctamente y el pago fue aceptado.
                </p>
              </td>
            </tr>
            <tr>
              <td style="padding:8px 34px 18px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#faf7f2;border-radius:14px;">
                  <tr>
                    <td style="padding:16px 18px;font-size:14px;color:#786b60;">Entrega</td>
                    <td align="right" style="padding:16px 18px;font-size:14px;font-weight:700;color:#1f1712;">{escape(entrega_label)}</td>
                  </tr>
                  <tr>
                    <td colspan="2" style="padding:0 18px 16px;font-size:13px;color:#786b60;text-align:right;">{escape(direccion_envio)}</td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:0 34px 8px;">
                <h2 style="margin:0 0 12px;font-family:Georgia,serif;font-size:22px;color:#1f1712;">Productos comprados</h2>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
                  <tr>
                    <th align="left" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Producto</th>
                    <th align="center" style="padding:0 12px 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Cant.</th>
                    <th align="right" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Subtotal</th>
                  </tr>
                  {productos_html_markup}
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:22px 34px 34px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#fff8df;border-radius:14px;border:1px solid #ead082;">
                  <tr>
                    <td style="padding:18px 20px;font-size:15px;color:#786b60;">Total abonado</td>
                    <td align="right" style="padding:18px 20px;font-size:22px;font-weight:800;color:#6e0e2e;">{pesos(pedido.total)}</td>
                  </tr>
                </table>
                <p style="margin:22px 0 0;font-size:14px;line-height:1.6;color:#786b60;">
                  Te vamos a avisar por mail cada avance importante de tu compra.
                </p>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""

    html_admin = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:680px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#6e0e2e;padding:26px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:28px;color:#f5d779;">Nueva compra pagada</div>
                <div style="font-size:12px;color:#f9e9ee;margin-top:7px;">Pedido #{pedido.id}</div>
              </td>
            </tr>
            <tr>
              <td style="padding:30px 34px 14px;">
                <h1 style="margin:0;font-family:Georgia,serif;font-size:28px;color:#1f1712;">{escape(cliente_nombre_completo)}</h1>
                <p style="margin:12px 0 0;font-size:14px;line-height:1.7;color:#4e433b;">
                  Email: <strong>{escape(pedido.cliente.user.email)}</strong><br>
                  DNI: <strong>{escape(pedido.cliente.dni)}</strong><br>
                  Telefono: <strong>{escape(pedido.cliente.telefono)}</strong>
                </p>
              </td>
            </tr>
            <tr>
              <td style="padding:8px 34px 18px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#faf7f2;border-radius:14px;">
                  <tr>
                    <td style="padding:16px 18px;font-size:14px;color:#786b60;">Envio elegido</td>
                    <td align="right" style="padding:16px 18px;font-size:14px;font-weight:700;color:#1f1712;">{escape(entrega_label)}</td>
                  </tr>
                  <tr>
                    <td colspan="2" style="padding:0 18px 16px;font-size:13px;color:#786b60;text-align:right;">{escape(direccion_envio)}</td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:0 34px 8px;">
                <h2 style="margin:0 0 12px;font-family:Georgia,serif;font-size:22px;color:#1f1712;">Productos</h2>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
                  <tr>
                    <th align="left" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Producto</th>
                    <th align="center" style="padding:0 12px 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Cant.</th>
                    <th align="right" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Subtotal</th>
                  </tr>
                  {productos_html_markup}
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:22px 34px 34px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#fff8df;border-radius:14px;border:1px solid #ead082;">
                  <tr>
                    <td style="padding:18px 20px;font-size:15px;color:#786b60;">Total cobrado</td>
                    <td align="right" style="padding:18px 20px;font-size:22px;font-weight:800;color:#6e0e2e;">{pesos(pedido.total)}</td>
                  </tr>
                </table>
              </td>
            </tr>
          </table>
        </td>
      </tr>
    </table>
  </body>
</html>
"""

    if pedido.cliente.user.email and not aviso_admin:
        send_mail(
            subject=f'Pago aprobado - Pedido #{pedido.id}',
            message=(
                f'Hola {nombre_cliente},\n\n'
                f'Tu pago fue aceptado y registramos el pedido #{pedido.id}.\n\n'
                f'Entrega: {entrega_label}\n'
                f'{direccion_envio}\n\n'
                f'Productos:\n{productos_texto_markup}\n\n'
                f'Total abonado: {pesos(pedido.total)}\n\n'
                f'Gracias por comprar en IndiraGold.'
            ),
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
            recipient_list=[pedido.cliente.user.email],
            fail_silently=True,
            html_message=html_cliente
        )

    if admin_email:
        send_mail(
            subject=f'{"[REVISAR] " if aviso_admin else ""}Nueva compra pagada - Pedido #{pedido.id}',
            message=(
                f'{aviso_admin + chr(10) + chr(10) if aviso_admin else ""}Nueva compra pagada.\n\n'
                f'Pedido: #{pedido.id}\n'
                f'Cliente: {cliente_nombre_completo}\n'
                f'Email: {pedido.cliente.user.email}\n'
                f'DNI: {pedido.cliente.dni}\n'
                f'Telefono: {pedido.cliente.telefono}\n\n'
                f'Envio: {entrega_label}\n'
                f'{direccion_envio}\n\n'
                f'Productos:\n{productos_texto_markup}\n\n'
                f'Total cobrado: {pesos(pedido.total)}'
            ),
            from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
            recipient_list=[admin_email],
            fail_silently=True,
            html_message=html_admin
        )


@admin_required
def estadisticas_ventas(request):
    """
    Muestra estadísticas de ventas con filtrado por período.
    """

    hoy = datetime.now().date()

    # Parámetros de filtro
    tipo_periodo = request.GET.get('tipo_periodo', '30dias')
    fecha_inicio_str = request.GET.get('fecha_inicio', '')
    fecha_fin_str = request.GET.get('fecha_fin', '')

    # Determinar rango de fechas
    if tipo_periodo == 'personalizado' and fecha_inicio_str and fecha_fin_str:

        try:
            fecha_inicio = datetime.strptime(
                fecha_inicio_str,
                '%Y-%m-%d'
            ).date()

            fecha_fin = datetime.strptime(
                fecha_fin_str,
                '%Y-%m-%d'
            ).date()

        except ValueError:

            # Fecha inválida: se avisa y se muestran los últimos 30 días (con el selector en 30 días)
            messages.warning(request, 'Las fechas del período no son válidas: se muestran los últimos 30 días.')
            tipo_periodo = '30dias'
            fecha_inicio = hoy - timedelta(days=30)
            fecha_fin = hoy

        if fecha_inicio > fecha_fin:
            # Rango invertido: se da vuelta en vez de mostrar todo en $0
            messages.warning(request, 'La fecha "desde" era posterior a la fecha "hasta": se invirtió el período.')
            fecha_inicio, fecha_fin = fecha_fin, fecha_inicio

    elif tipo_periodo == 'hoy':

        fecha_inicio = hoy
        fecha_fin = hoy

    elif tipo_periodo == '7dias':

        fecha_inicio = hoy - timedelta(days=7)
        fecha_fin = hoy

    elif tipo_periodo == 'semana':
        # Semana actual (lunes a hoy)
        fecha_inicio = hoy - timedelta(days=hoy.weekday())
        fecha_fin = hoy

    elif tipo_periodo == 'mes':
        # Mes actual
        fecha_inicio = hoy.replace(day=1)
        fecha_fin = hoy

    elif tipo_periodo == 'ano':
        # Año actual
        fecha_inicio = hoy.replace(month=1, day=1)
        fecha_fin = hoy

    elif tipo_periodo == '90dias':

        fecha_inicio = hoy - timedelta(days=90)
        fecha_fin = hoy

    else:

        fecha_inicio = hoy - timedelta(days=30)
        fecha_fin = hoy

    # Pedidos del período (todos, para el cuadro "Pedidos por estado")
    pedidos_periodo = Pedido.objects.filter(
        created_at__date__gte=fecha_inicio,
        created_at__date__lte=fecha_fin
    )

    # Solo cuentan como venta los pedidos confirmados (pago aceptado en adelante).
    # Pendientes, rechazados, cancelados y vencidos no son ventas.
    pedidos = pedidos_periodo.filter(estado__in=Pedido.ESTADOS_CON_STOCK_DESCONTADO)
    pedidos_pendientes = pedidos_periodo.filter(estado='pendiente')
    pendientes_cantidad = pedidos_pendientes.count()
    pendientes_total = pedidos_pendientes.aggregate(total=Sum('total'))['total'] or Decimal('0.00')

    # Notas de crédito emitidas sobre las ventas del período: restan de lo vendido
    # (de pedidos confirmados y de ventas del local del período; las anuladas no cuentan)
    total_notas_credito = (
        NotaCredito.objects.filter(
            Q(pedido__in=pedidos)
            | Q(
                venta_local__eliminada=False,
                venta_local__created_at__date__gte=fecha_inicio,
                venta_local__created_at__date__lte=fecha_fin,
            )
        ).exclude(estado='anulada').aggregate(total=Sum('monto'))['total']
        or Decimal('0.00')
    )

    # Estadísticas generales
    importes_online = pedidos.aggregate(
        total=Sum('total'), cupones=Sum('descuento_monto'), cobrado=Sum('monto_pagado'),
    )
    total_ventas = importes_online['total'] or Decimal('0.00')
    total_cupones = importes_online['cupones'] or Decimal('0.00')

    cantidad_pedidos = pedidos.count()

    promedio_por_pedido = (
        total_ventas / cantidad_pedidos
        if cantidad_pedidos > 0
        else Decimal('0.00')
    )

    # Pedidos por estado
    pedidos_por_estado = (
        pedidos_periodo.values('estado')
        .annotate(
            cantidad=Count('id'),
            total=Sum('total')
        )
        .order_by('-cantidad')
    )

    estados_dict = {
        valor: label
        for valor, label in Pedido.ESTADOS
    }

    for item in pedidos_por_estado:

        item['estado_label'] = estados_dict.get(
            item['estado'],
            item['estado']
        )

    # Ventas presenciales del período: también son ventas (top, por tipo y evolución).
    # Filtro explícito eliminada=False (no depender únicamente del Manager por defecto).
    ventas_locales_periodo = VentaLocal.objects.filter(
        eliminada=False,
        created_at__date__gte=fecha_inicio,
        created_at__date__lte=fecha_fin,
    )
    importes_local = ventas_locales_periodo.aggregate(
        cantidad=Count('id'), total=Sum('total'), cobrado=Sum('monto_pagado'),
        retenciones=Sum('retencion'), deuda=Sum('saldo_pendiente'),
    )
    pagos_locales_sin_retencion = PagoVentaLocal.objects.filter(
        venta__in=ventas_locales_periodo, retencion__isnull=True,
    ).count()
    total_ventas_locales = importes_local['total'] or Decimal('0.00')

    etiquetas_pago = dict(Pedido.METODOS_PAGO) | dict(VentaLocal.METODOS_PAGO)
    descuentos_por_medio = {}
    total_descuentos_pago = Decimal('0.00')
    for canal, ventas in (('online', pedidos), ('local', ventas_locales_periodo)):
        filas = ventas.filter(descuento_pago_monto__gt=0).values('metodo_pago').annotate(
            descuento=Sum('descuento_pago_monto'),
        ).order_by()
        for fila in filas:
            metodo = fila['metodo_pago']
            importe = fila['descuento']
            medio = descuentos_por_medio.setdefault(metodo, {
                'medio': etiquetas_pago.get(metodo, metodo or 'Sin especificar'),
                'online': Decimal('0.00'), 'local': Decimal('0.00'), 'total': Decimal('0.00'),
            })
            medio[canal] = importe
            medio['total'] += importe
            total_descuentos_pago += importe

    total_descuentos = total_descuentos_pago + total_cupones
    total_vendido = total_ventas + total_ventas_locales

    # Productos más vendidos: pedidos confirmados + ventas presenciales
    acumulado_top = {}
    filas_pedidos = (
        PedidoItem.objects.filter(pedido__in=pedidos)
        .values('variante__producto__nombre')
        .annotate(cantidad_total=Sum('cantidad'), ingresos=Sum('precio_total'))
    )
    filas_locales = (
        VentaLocalItem.objects.filter(venta__in=ventas_locales_periodo, venta__eliminada=False)
        .values('producto__nombre')
        .annotate(cantidad_total=Sum('cantidad'), ingresos=Sum('subtotal'))
    )
    for nombre, fila in [(f['variante__producto__nombre'], f) for f in filas_pedidos] + [(f['producto__nombre'], f) for f in filas_locales]:
        actual = acumulado_top.setdefault(nombre, {'variante__producto__nombre': nombre, 'cantidad_total': 0, 'ingresos': Decimal('0.00')})
        actual['cantidad_total'] += fila['cantidad_total'] or 0
        actual['ingresos'] += fila['ingresos'] or Decimal('0.00')
    for actual in acumulado_top.values():
        actual['precio_promedio'] = (
            actual['ingresos'] / actual['cantidad_total'] if actual['cantidad_total'] else Decimal('0.00')
        )
    productos_top = sorted(acumulado_top.values(), key=lambda fila: fila['cantidad_total'], reverse=True)[:6]

    # Ventas por tipo
    ventas_por_tipo = (
        pedidos.values('tipo_venta')
        .annotate(
            cantidad=Count('id'),
            total=Sum('total'),
            cobrado=Sum('monto_pagado'),
        )
        .order_by('-cantidad')
    )

    tipos_venta_dict = {
        valor: label
        for valor, label in Pedido.TIPOS_VENTA
    }

    ventas_por_tipo = list(ventas_por_tipo)
    for item in ventas_por_tipo:

        item['tipo_label'] = tipos_venta_dict.get(
            item['tipo_venta'],
            item['tipo_venta']
        )

    if importes_local['cantidad']:
        ventas_por_tipo.append({
            'tipo_venta': 'venta_local',
            'tipo_label': 'Ventas en el local',
            'cantidad': importes_local['cantidad'],
            'total': total_ventas_locales,
            'cobrado': importes_local['cobrado'] or Decimal('0.00'),
        })
        ventas_por_tipo.sort(key=lambda item: item['cantidad'], reverse=True)

    # Evolución diaria
    evolucion_diaria = []

    # El gráfico sigue el período elegido (antes siempre mostraba los últimos 30 días); si el
    # período es muy largo se muestran sus últimos 92 días para que el gráfico se lea
    inicio_grafico = max(fecha_inicio, fecha_fin - timedelta(days=91))
    cobros_por_dia = {}
    for ventas in (pedidos, ventas_locales_periodo):
        filas = ventas.filter(created_at__date__gte=inicio_grafico).annotate(
            dia=TruncDate('created_at'),
        ).values('dia').annotate(cantidad=Count('id'), cobrado=Sum('monto_pagado')).order_by()
        for fila in filas:
            dia = cobros_por_dia.setdefault(fila['dia'], {'cantidad': 0, 'total': Decimal('0.00')})
            dia['cantidad'] += fila['cantidad']
            dia['total'] += fila['cobrado'] or Decimal('0.00')

    for i in range((fecha_fin - inicio_grafico).days + 1):
        fecha = inicio_grafico + timedelta(days=i)
        dia = cobros_por_dia.get(fecha, {'cantidad': 0, 'total': Decimal('0.00')})
        evolucion_diaria.append({
            'fecha': fecha.strftime('%d/%m/%Y'),
            **dia,
        })

    # Gastos en el período
    total_gastos = (
        Gasto.objects.filter(
            fecha__gte=fecha_inicio,
            fecha__lte=fecha_fin
        ).aggregate(total=Sum('monto'))['total']
        or Decimal('0.00')
    )

    # Costos de cobro de Mercado Pago en pedidos online, según lo que informó la API en cada pago:
    # costos del comercio + otros descuentos (= bruto - neto). El neto no se vuelve a restar, así
    # ningún cargo se descuenta dos veces. Los cargos que paga la clienta no son costo del comercio.
    pagos_online = Pago.objects.filter(pedido__in=pedidos)
    retenciones_mp = Decimal('0.00')
    pagos_sin_costos = 0
    for monto, costos, otros, neto in pagos_online.values_list(
        'monto', 'retencion_mercado_pago', 'otros_descuentos_mercado_pago', 'neto_recibido',
    ):
        if neto is not None:
            # El neto de la API ya incluye todos los descuentos al comercio; no volver a sumar cargos.
            retenciones_mp += monto - neto
        elif costos is not None and otros is not None:
            retenciones_mp += costos + otros
        else:
            # Con datos parciales solo se suma lo conocido y se advierte que el total no es completo.
            retenciones_mp += costos or Decimal('0.00')
            retenciones_mp += otros or Decimal('0.00')
            pagos_sin_costos += 1

    # Neto recibido (lo que realmente entró en la billetera por MP)
    total_neto_recibido = (
        Pago.objects.filter(
            pedido__in=pedidos
        ).aggregate(total=Sum('neto_recibido'))['total']
        or Decimal('0.00')
    )

    # VentaLocal.retencion es el agregado histórico de sus cobros; no sumar PagoVentaLocal además
    # porque duplicaría las retenciones de los pagos que ya tienen detalle individual.
    retenciones_presenciales = importes_local['retenciones'] or Decimal('0.00')

    # Retenciones estimadas de los pagos de pedidos confirmados a mano (tarjeta o Mercado Pago QR/link/Point).
    # Mismo período que ingresos_brutos (fecha del pedido). No se duplican con Pago: un pedido pagado por
    # la API nace saldado y no tiene cobros manuales.
    pagos_manuales = PagoPedido.objects.filter(pedido__in=pedidos)
    retenciones_pagos_pedido = pagos_manuales.aggregate(total=Sum('retencion'))['total'] or Decimal('0.00')
    # Cobros con tarjeta o MP sin retención calculada (anteriores a esta versión): se avisan, no son $0
    pagos_sin_retencion = pagos_manuales.filter(
        metodo_pago__in=('tarjeta', 'mercado_pago'), retencion__isnull=True,
    ).count()
    pagos_retencion_desconocida = (
        pagos_sin_costos + pagos_sin_retencion + pagos_locales_sin_retencion
    )

    # Total retenciones = costos de Mercado Pago online + pedidos confirmados a mano + retenciones del local
    total_retenciones = retenciones_mp + retenciones_pagos_pedido + retenciones_presenciales

    # Deudas: saldo sin cobrar de los pedidos confirmados y de las ventas del local del período
    total_deudas = (
        (pedidos.aggregate(total=Sum('deuda'))['total'] or Decimal('0.00'))
        + (importes_local['deuda'] or Decimal('0.00'))
    )

    # Total con deudas (ventas confirmadas incluyendo lo que falta cobrar), menos notas de crédito
    total_con_deudas = total_vendido - total_notas_credito

    # Lo realmente cobrado = monto_pagado de pedidos + monto_pagado de ventas locales
    ingresos_brutos = (importes_online['cobrado'] or Decimal('0.00')) + (importes_local['cobrado'] or Decimal('0.00'))

    # Neto negocio = lo cobrado - notas de crédito - gastos - costos y retenciones de cobro. Las deudas
    # todavía no cobradas no cuentan (antes partía de las ventas, con deudas incluidas).
    neto_negocio = ingresos_brutos - total_notas_credito - total_gastos - total_retenciones

    context = {
        'total_ventas': total_ventas,
        'cantidad_pedidos': cantidad_pedidos,
        'promedio_por_pedido': promedio_por_pedido,
        'pedidos_por_estado': pedidos_por_estado,
        'productos_top': productos_top,
        'ventas_por_tipo': ventas_por_tipo,
        'evolucion_diaria': evolucion_diaria,
        'tipo_periodo': tipo_periodo,
        'fecha_inicio': fecha_inicio,
        'fecha_fin': fecha_fin,
        'fecha_inicio_str': fecha_inicio.strftime('%Y-%m-%d'),
        'fecha_fin_str': fecha_fin.strftime('%Y-%m-%d'),
        # Nuevos campos
        'total_gastos': total_gastos,
        'total_deudas': total_deudas,
        'total_retenciones': total_retenciones,
        'pagos_sin_costos': pagos_sin_costos,
        'retenciones_mp_online': retenciones_mp,
        'retenciones_pagos_pedido': retenciones_pagos_pedido,
        'retenciones_presenciales': retenciones_presenciales,
        'pagos_locales_sin_retencion': pagos_locales_sin_retencion,
        'pagos_sin_retencion': pagos_sin_retencion,
        'pagos_retencion_desconocida': pagos_retencion_desconocida,
        'neto_negocio_parcial': pagos_retencion_desconocida > 0,
        'total_neto_recibido': total_neto_recibido,
        'total_con_deudas': total_con_deudas,
        'total_original': total_vendido + total_descuentos,
        'total_vendido': total_vendido,
        'total_descuentos': total_descuentos,
        'total_cupones': total_cupones,
        'descuentos_por_medio': sorted(descuentos_por_medio.values(), key=lambda medio: medio['medio']),
        'ingresos_brutos': ingresos_brutos,
        'neto_negocio': neto_negocio,
        'total_notas_credito': total_notas_credito,
        'pendientes_cantidad': pendientes_cantidad,
        'pendientes_total': pendientes_total,
    }

    return render(
        request,
        'pedidos/estadisticas_ventas.html',
        context
    )


@login_required
def pago_transferencia(request, pedido_id):
    """Datos para transferir (CBU/alias, monto, comprobante por WhatsApp y productos) de un pedido
    por transferencia. Antes se veían una sola vez, en la respuesta del checkout."""
    pedido = get_object_or_404(
        Pedido.objects.prefetch_related('items__variante__producto', 'items__variante__talle'),
        id=pedido_id,
        cliente__user=request.user,
    )
    if pedido.metodo_pago != 'transferencia':
        return redirect('pedidos:estado_pedido', pedido_id=pedido.id)
    return render(request, 'pedidos/pago_transferencia_pendiente.html', {
        'pedido': pedido,
        'items': pedido.items.all(),
        'configuracion_pago': ConfiguracionPago.actual(),
        'whatsapp_url': whatsapp_transferencia_url(pedido),
        'whatsapp_numero': whatsapp_numero_visible(),
    })


@login_required
def estado_pedido(request, pedido_id):

    pedido = get_object_or_404(
        Pedido.objects.select_related('envio'),
        id=pedido_id,
        cliente__user=request.user
    )
    envio = getattr(pedido, 'envio', None)

    if pedido.metodo_entrega == 'local':

        flujo = [
            'pendiente',
            'aceptado',
            'en_preparacion',
            'listo_retirar',
            'entregado'
        ]

    else:

        flujo = [
            'pendiente',
            'aceptado',
            'en_preparacion',
            'preparando_envio',
            'enviado',
            'entregado'
        ]

    nombres = {
        'pendiente': 'Pendiente de confirmación',
        'aceptado': 'Pago aceptado',
        'en_preparacion': 'En preparación',
        'listo_retirar': 'Listo para retirar',
        'preparando_envio': 'Preparando envío',
        'enviado': 'Paquete enviado',
        'entregado': 'Entregado',
    }

    # Pedidos cerrados sin entregar (rechazado, cancelado, vencido) o en un estado que no
    # corresponde al método de entrega: no se dibuja la línea de tiempo, se informa el estado
    mensajes_estado = {
        'rechazado': 'El pago de este pedido fue rechazado. Si ya pagaste, escribinos con el comprobante.',
        'cancelado': 'Este pedido fue cancelado. Si tenés dudas, escribinos.',
        'vencido': 'Este pedido venció porque no recibimos el pago a tiempo.',
    }
    if pedido.estado not in flujo:
        return render(
            request,
            'pedidos/estado_pedido.html',
            {
                'pedido': pedido,
                'pasos': [],
                'estado_cerrado': mensajes_estado.get(
                    pedido.estado,
                    f'Estado actual: {pedido.get_estado_display()}.'
                ),
                'envio': envio,
                'seguimiento_url': url_seguimiento_envio(envio),
            }
        )

    indice_actual = flujo.index(pedido.estado)

    pasos = []

    for i, estado in enumerate(flujo):

        pasos.append({
            'nombre': nombres[estado],
            'descripcion': '',
            'completado': i < indice_actual,
            'actual': i == indice_actual,
        })

    return render(
        request,
        'pedidos/estado_pedido.html',
        {
            'pedido': pedido,
            'pasos': pasos,
            'envio': envio,
            'seguimiento_url': url_seguimiento_envio(envio),
        }
    )
@login_required
def mis_pedidos(request):

    pedidos = Pedido.objects.filter(
        cliente__user=request.user
    ).order_by('-created_at')

    return render(
        request,
        'pedidos/mis_pedidos.html',
        {
            'pedidos': pedidos
        }
    )


def item_carrito_de_request(request, carrito, variante_id):
    """Ítem del carrito a modificar: por su id (item_id) si viene, porque el mismo talle puede
    estar en varias líneas de distintos colores; si no, el primero de esa variante."""
    item_id = request.POST.get('item_id')
    if item_id:
        return get_object_or_404(CarritoItem, carrito=carrito, id=item_id)
    item = CarritoItem.objects.filter(carrito=carrito, variante_id=variante_id).order_by('id').first()
    if not item:
        raise Http404('El producto ya no está en el carrito.')
    return item


@login_required
@require_POST
def aumentar_cantidad(request, variante_id):

    carrito = get_or_create_cart(request)
    if carrito is None:
        return redirect('home:home')

    item = item_carrito_de_request(request, carrito, variante_id)

    variante_color = obtener_variante_color(item.variante, item.color_nombre)
    if variante_color is not None:
        cantidad_actual = cantidad_variante_en_carrito_bd(
            carrito, item.variante_id, color_nombre=variante_color.color.nombre
        )
        limite_stock = variante_color.stock
    elif usa_stock_por_color(item.variante):
        cantidad_actual = item.cantidad
        limite_stock = stock_disponible(item.variante, item.color_nombre)
    else:
        cantidad_actual = cantidad_variante_en_carrito_bd(carrito, item.variante_id)
        limite_stock = item.variante.stock

    if cantidad_actual < limite_stock:

        item.cantidad += 1
        item.save()
        sincronizar_sesion_carrito(request.session, carrito)

    else:

        messages.error(
            request,
            'No hay más stock disponible de este talle y color.'
        )

    return redirect('pedidos:checkout')
@login_required
@require_POST
def disminuir_cantidad(request, variante_id):

    carrito = get_or_create_cart(request)
    if carrito is None:
        return redirect('home:home')

    item = item_carrito_de_request(request, carrito, variante_id)

    item.cantidad -= 1

    if item.cantidad <= 0:
        item.delete()

    else:
        item.save()

    sincronizar_sesion_carrito(request.session, carrito)
    return redirect('pedidos:checkout')


@admin_required
@require_POST
def actualizar_estado_pedido(request, pedido_id):

    pedido = get_object_or_404(
        Pedido.objects.select_related(
            'cliente',
            'cliente__user'
        ).prefetch_related(
            'items__variante__producto',
            'items__variante__talle',
            'items__variante__colores',
        ),
        id=pedido_id
    )

    nuevo_estado = request.POST.get('estado')
    estado_anterior = pedido.estado

    estados_validos = [
        estado[0]
        for estado in Pedido.ESTADOS
    ]

    if nuevo_estado in estados_validos:
        try:
            with transaction.atomic():
                # Fila bloqueada: dos cambios simultáneos (doble clic, dos pestañas) se aplican de a
                # uno y el segundo ve el estado ya cambiado (no mueve stock dos veces)
                bloqueado = Pedido.objects.select_for_update().get(pk=pedido.pk)
                estado_anterior = bloqueado.estado
                cambiar_estado_pedido(bloqueado, nuevo_estado)
                bloqueado.save()
            pedido.estado = bloqueado.estado
        except ValueError as error:
            messages.error(request, str(error))
            return redirect('pedidos:gestion_pedidos')

        if estado_anterior != nuevo_estado and pedido.cliente.user.email:
            estados_dict = dict(Pedido.ESTADOS)
            productos = []
            productos_html = []

            for item in pedido.items.all():
                colores = item.color_nombre or ', '.join(
                    color.nombre
                    for color in item.variante.colores.all()
                )
                talle = item.variante.talle.nombre if item.variante.talle else 'Sin talle'
                detalle_color = f' - Color: {colores}' if colores else ''

                productos.append(
                    f'- {item.variante.producto.nombre} '
                    f'(Talle: {talle}{detalle_color}) '
                    f'x{item.cantidad} - {pesos(item.precio_total)}'
                )
                productos_html.append(
                    '<tr>'
                    f'<td style="padding:14px 0;border-bottom:1px solid #efe7dc;">'
                    f'<strong style="color:#1f1712;">{escape(item.variante.producto.nombre)}</strong>'
                    f'<div style="font-size:13px;color:#786b60;margin-top:4px;">'
                    f'Talle {escape(talle)}{escape(detalle_color)}'
                    f'</div>'
                    f'</td>'
                    f'<td align="center" style="padding:14px 12px;border-bottom:1px solid #efe7dc;color:#1f1712;">'
                    f'{item.cantidad}'
                    f'</td>'
                    f'<td align="right" style="padding:14px 0;border-bottom:1px solid #efe7dc;color:#1f1712;font-weight:700;">'
                    f'{pesos(item.precio_total)}'
                    f'</td>'
                    '</tr>'
                )

            estado_anterior_label = estados_dict.get(estado_anterior, estado_anterior)
            estado_nuevo_label = pedido.get_estado_display()
            nombre_cliente = pedido.cliente.user.first_name or pedido.cliente.user.username
            productos_html_markup = ''.join(productos_html)
            html_message = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:640px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#1f1712;padding:28px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:30px;letter-spacing:.04em;color:#d2ad3f;">IndiraGold</div>
                <div style="font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#eee3cf;margin-top:6px;">Actualizacion de pedido</div>
              </td>
            </tr>
            <tr>
              <td style="padding:34px 34px 10px;">
                <p style="margin:0 0 8px;font-size:15px;color:#786b60;">Hola {escape(nombre_cliente)},</p>
                <h1 style="margin:0;font-family:Georgia,serif;font-size:30px;line-height:1.12;color:#6e0e2e;">Tu compra cambio de estado</h1>
                <p style="margin:14px 0 0;font-size:15px;line-height:1.6;color:#4e433b;">
                  Te avisamos que actualizamos el estado del pedido <strong>#{pedido.id}</strong>.
                </p>
              </td>
            </tr>
            <tr>
              <td style="padding:18px 34px 8px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0">
                  <tr>
                    <td style="width:50%;padding:14px;background:#faf7f2;border:1px solid #efe7dc;border-radius:14px 0 0 14px;">
                      <div style="font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Antes</div>
                      <div style="font-size:15px;font-weight:700;color:#6e0e2e;margin-top:6px;">{escape(estado_anterior_label)}</div>
                    </td>
                    <td style="width:50%;padding:14px;background:#fff8df;border:1px solid #ead082;border-left:0;border-radius:0 14px 14px 0;">
                      <div style="font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b7a18;">Ahora</div>
                      <div style="font-size:15px;font-weight:700;color:#6e0e2e;margin-top:6px;">{escape(estado_nuevo_label)}</div>
                    </td>
                  </tr>
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:24px 34px 8px;">
                <h2 style="margin:0 0 12px;font-family:Georgia,serif;font-size:22px;color:#1f1712;">Productos comprados</h2>
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">
                  <tr>
                    <th align="left" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Producto</th>
                    <th align="center" style="padding:0 12px 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Cant.</th>
                    <th align="right" style="padding:0 0 10px;border-bottom:1px solid #d8cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.12em;color:#9b8978;">Subtotal</th>
                  </tr>
                  {productos_html_markup}
                </table>
              </td>
            </tr>
            <tr>
              <td style="padding:22px 34px 34px;">
                <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#faf7f2;border-radius:14px;">
                  <tr>
                    <td style="padding:18px 20px;font-size:15px;color:#786b60;">Total del pedido</td>
                    <td align="right" style="padding:18px 20px;font-size:22px;font-weight:800;color:#6e0e2e;">{pesos(pedido.total)}</td>
                  </tr>
                </table>
                <p style="margin:22px 0 0;font-size:14px;line-height:1.6;color:#786b60;">
                  Gracias por comprar en IndiraGold. Te vamos a seguir avisando cada avance importante de tu pedido.
                </p>
              </td>
            </tr>
          </table>
          <div style="max-width:640px;margin-top:16px;font-size:12px;color:#9b8978;text-align:center;">
            IndiraGold
          </div>
        </td>
      </tr>
    </table>
  </body>
</html>
"""

            send_mail(
                subject=f'Actualizacion de tu pedido #{pedido.id}',
                message=(
                    f'Hola {nombre_cliente},\n\n'
                    f'Te avisamos que el estado de tu compra cambio.\n\n'
                    f'Pedido: #{pedido.id}\n'
                    f'Estado anterior: {estado_anterior_label}\n'
                    f'Estado nuevo: {estado_nuevo_label}\n\n'
                    f'Productos comprados:\n'
                    f'{chr(10).join(productos)}\n\n'
                    f'Total del pedido: {pesos(pedido.total)}\n\n'
                    f'Gracias por comprar en IndiraGold.'
                ),
                from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', None),
                recipient_list=[pedido.cliente.user.email],
                fail_silently=True,
                html_message=html_message
            )

        messages.success(
            request,
            f'Estado del pedido #{pedido.id} actualizado.'
        )

        return redirect('pedidos:gestion_pedidos')

    return redirect('pedidos:gestion_pedidos')


@admin_required
@require_POST
def actualizar_tracking_envio(request, pedido_id):
    pedido = get_object_or_404(Pedido.objects.select_related('envio'), id=pedido_id)
    envio = getattr(pedido, 'envio', None) or crear_envio_pedido(pedido)

    if not envio:
        messages.error(request, 'Este pedido no tiene envio asociado.')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    tracking = (request.POST.get('tracking') or '').strip()
    envio.tracking = tracking or None
    envio.error = ''
    envio.save(update_fields=['tracking', 'error', 'updated_at'])

    if tracking:
        messages.success(request, 'Codigo de seguimiento guardado.')
    else:
        messages.success(request, 'Codigo de seguimiento eliminado.')

    return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)


@admin_required
def ventas_presenciales(request):

    ventas = VentaLocal.objects.filter(eliminada=False).select_related(
        'cliente',
        'cliente__user',
        'direccion'
    ).prefetch_related('items').order_by('-created_at')

    # FILTROS

    q = request.GET.get('q', '')
    # Día, mes y año: solo números en rango (un año mal tipeado como 20266 daba error 500); si no, se ignoran
    def numero_en_rango(valor, minimo, maximo):
        valor = (valor or '').strip()
        return valor if valor.isdigit() and minimo <= int(valor) <= maximo else ''

    dia = numero_en_rango(request.GET.get('dia'), 1, 31)
    mes = numero_en_rango(request.GET.get('mes'), 1, 12)
    anio = numero_en_rango(request.GET.get('anio'), 2000, 2100)
    filtros_invalidos = any(
        (request.GET.get(campo) or '').strip() and not valor
        for campo, valor in (('dia', dia), ('mes', mes), ('anio', anio))
    )
    if filtros_invalidos:
        messages.warning(request, 'Revisá el día, mes o año del filtro: se ignoró lo que no es una fecha válida.')

    if q:

        ventas = ventas.filter(

            Q(cliente__user__first_name__icontains=q)

            |

            Q(cliente__user__last_name__icontains=q)

            |

            Q(cliente__user__email__icontains=q)

        )

    if dia:

        ventas = ventas.filter(
            created_at__day=dia
        )

    if mes:

        ventas = ventas.filter(
            created_at__month=mes
        )

    if anio:

        ventas = ventas.filter(
            created_at__year=anio
        )

    # PAGINACIÓN

    paginator = Paginator(
        ventas,
        10
    )

    page_number = request.GET.get('page')

    page_obj = paginator.get_page(
        page_number
    )

    configuracion_pago = ConfiguracionPago.actual()
    return render(
        request,
        'pedidos/ventas_presenciales.html',
        {
            'ventas': page_obj.object_list,
            'page_obj': page_obj,
            'opciones_flex': OpcionEnvioFlex.objects.filter(activo=True),
            'descuentos_venta_local': {
                metodo: porcentaje_pago(configuracion_pago, metodo)
                for metodo in METODOS_PAGO_PRESENCIAL
            },
            'q': q,
            'dia': dia,
            'mes': mes,
            'anio': anio,
        }
    )
@require_POST
@admin_required
@transaction.atomic
def registrar_venta_local(request):

    try:
        data = json.loads(request.body)

        cliente_id = data.get('cliente_id')

        productos = data.get('productos')
        
        metodo_pago = data.get('metodo_pago', 'efectivo')
        metodo_entrega = data.get('metodo_entrega', 'local')
        direccion_id = data.get('direccion_id')
        es_regalo = bool(data.get('es_regalo'))
        
        nueva_deuda = leer_monto(data.get('nueva_deuda') or 0)

        if nueva_deuda is None:
            return JsonResponse({
                'success': False,
                'error': 'El monto de la deuda no es válido'
            }, status=400)

        if not cliente_id or not productos:

            return JsonResponse({

                'success': False,
                'error': 'Faltan cliente o productos'

            })
        
        if metodo_pago not in METODOS_PAGO_PRESENCIAL:
            return JsonResponse({
                'success': False,
                'error': 'Método de pago inválido'
            })

        if metodo_entrega not in ['local', 'envio']:
            return JsonResponse({
                'success': False,
                'error': 'Método de entrega inválido'
            }, status=400)

        cliente = Cliente.objects.get(
            user_id=cliente_id
        )

        direccion = None
        opcion_flex = None
        costo_envio = Decimal('0.00')
        if metodo_entrega == 'envio':
            direccion = Direccion.objects.filter(
                id=direccion_id,
                cliente=cliente
            ).first()
            if not direccion:
                return JsonResponse({
                    'success': False,
                    'error': 'Seleccioná una dirección de envío'
                }, status=400)
            if OpcionEnvioFlex.objects.filter(activo=True).exists():
                opcion_flex = OpcionEnvioFlex.objects.filter(id=data.get('opcion_flex_id') or None, activo=True).first()
                if not opcion_flex:
                    return JsonResponse({
                        'success': False,
                        'error': 'Elegí la opción de envío'
                    }, status=400)
                if not opcion_flex.incluye_direccion(direccion):
                    return JsonResponse({
                        'success': False,
                        'error': f'La dirección no está dentro de las zonas de {opcion_flex.nombre}'
                    }, status=400)
                costo_envio = opcion_flex.costo_actual

        # Validar todos los ítems y la deuda ANTES de guardar nada, para no dejar
        # ventas a medias ni descontar stock si algo falla.
        subtotal_productos = Decimal('0.00')
        lineas = []
        pedidas_por_variante = {}

        # Bloquea los talles de la venta en orden de id (igual que el checkout online), así una venta
        # en el local y una compra online simultáneas no se traban; el stock se valida bloqueado
        ids_variantes = sorted({str(item.get('variante_id')) for item in productos if str(item.get('variante_id')).isdigit()})
        list(Variante.objects.select_for_update(of=('self',)).filter(id__in=ids_variantes).order_by('id'))

        for item in productos:

            variante = Variante.objects.select_for_update(of=('self',)).select_related('producto').get(
                id=item.get('variante_id')
            )

            try:
                cantidad = int(item.get('cantidad'))
            except (TypeError, ValueError):
                cantidad = 0

            if cantidad < 1:
                return JsonResponse({
                    'success': False,
                    'error': 'La cantidad debe ser mayor a cero'
                }, status=400)

            color = (item.get('color') or '').strip()
            clave_stock = (variante.id, color.lower())
            pedidas_por_variante[clave_stock] = pedidas_por_variante.get(clave_stock, 0) + cantidad

            try:
                validar_stock(variante, pedidas_por_variante[clave_stock], color)
            except ValueError as error:
                return JsonResponse({
                    'success': False,
                    'error': str(error)
                }, status=400)

            # Mismo precio que en la tienda: aumento y oferta activos aplicados
            precio_unitario = precio_unitario_vigente(variante)

            subtotal = precio_unitario * cantidad
            subtotal_productos += subtotal
            lineas.append((variante, color, cantidad, precio_unitario, subtotal))

        configuracion_pago = ConfiguracionPago.actual()
        totales = calcular_totales(
            subtotal_productos, costo_envio, porcentaje_pago(configuracion_pago, metodo_pago),
        )
        total = totales['total']

        if 'total_previsualizado' in data and leer_monto(data['total_previsualizado']) != total:
            return JsonResponse({
                'success': False,
                'error': 'Cambió el total de la venta. Recargá la página y revisá los importes antes de confirmar.',
            }, status=409)

        if nueva_deuda < 0:
            return JsonResponse({
                'success': False,
                'error': 'La deuda no puede ser negativa'
            }, status=400)
        if nueva_deuda > total:
            return JsonResponse({
                'success': False,
                'error': 'La deuda no puede ser mayor al total de la venta'
            }, status=400)

        venta = VentaLocal.objects.create(

            cliente=cliente,

            total=total,
            descuento_pago_porcentaje=totales['porcentaje'],
            descuento_pago_monto=totales['descuento'],

            monto_pagado=0,

            saldo_pendiente=0,

            estado_pago='PAGADO',
            
            metodo_pago=metodo_pago,
            metodo_entrega=metodo_entrega,
            direccion=direccion,
            es_regalo=es_regalo,
            costo_envio=costo_envio,
            opcion_flex=opcion_flex,
            stock_descontado=True,
        )

        for variante, color, cantidad, precio_unitario, subtotal in lineas:

            VentaLocalItem.objects.create(

                venta=venta,

                producto=variante.producto,

                variante=variante,

                color=color,

                cantidad=cantidad,

                precio_unitario=precio_unitario,

                subtotal=subtotal

            )

            descontar_stock_variante(variante, cantidad, color)

        monto_pagado = total - nueva_deuda
        saldo_pendiente = nueva_deuda

        if saldo_pendiente > 0:
            estado_pago = 'PARCIAL'
        else:
            estado_pago = 'PAGADO'

        venta.total = total
        venta.monto_pagado = monto_pagado
        venta.saldo_pendiente = saldo_pendiente
        venta.estado_pago = estado_pago

        # Retención estimada solo sobre lo cobrado ahora y con el % del medio usado (Posnet para
        # tarjeta, el de Mercado Pago en el local para Mercado Pago). Lo que queda debiendo no
        # tiene retención hasta que se cobra.
        porcentaje_retencion, retencion_cobro = datos_retencion_cobro(monto_pagado, metodo_pago, configuracion_pago)
        venta.retencion = retencion_cobro

        venta.save()
        if saldo_pendiente > 0:
            cliente.deuda_total += saldo_pendiente
            cliente.save(update_fields=['deuda_total'])
        if monto_pagado > 0:

            PagoVentaLocal.objects.create(

                venta=venta,

                monto=monto_pagado,

                metodo_pago=metodo_pago,

                retencion=retencion_cobro,
                retencion_porcentaje=porcentaje_retencion,
                retencion_origen='al_cobrar',
            )

        return JsonResponse({

            'success': True,
            'venta_id': venta.id,
            'mensaje': f'Venta registrada. Deuda: {pesos(saldo_pendiente)}' if saldo_pendiente > 0 else 'Venta completada'

        })
    
    except Cliente.DoesNotExist:
        transaction.set_rollback(True)
        return JsonResponse({
            'success': False,
            'error': 'Cliente no encontrado'
        }, status=404)
    except Variante.DoesNotExist:
        transaction.set_rollback(True)
        return JsonResponse({
            'success': False,
            'error': 'Producto no encontrado'
        }, status=404)
    except json.JSONDecodeError:
        return JsonResponse({
            'success': False,
            'error': 'Formato de datos inválido'
        }, status=400)
    except Exception:
        transaction.set_rollback(True)
        # El detalle técnico va al log; a la pantalla, un mensaje entendible
        logger.exception('Error al registrar una venta presencial')
        return JsonResponse({
            'success': False,
            'error': 'No pudimos registrar la venta. Probá de nuevo en unos segundos.'
        }, status=400)


@admin_required
def detalle_venta_local(request, venta_id):

    venta = get_object_or_404(
        VentaLocal.objects.filter(eliminada=False),
        id=venta_id
    )

    items = venta.items.select_related('producto', 'variante__talle').all()

    data = {

        'id': venta.id,
        'cliente_user_id': venta.cliente.user_id,
        'direccion_id': venta.direccion_id,
        'opcion_flex_id': venta.opcion_flex_id,
        'opcion_flex_nombre': venta.opcion_flex.nombre if venta.opcion_flex else '',

        'cliente': (
            f'{venta.cliente.user.first_name} '
            f'{venta.cliente.user.last_name}'
        ),

        'fecha': timezone.localtime(venta.created_at).strftime(
            '%d/%m/%Y %H:%M'
        ),

        'total': float(venta.total),
        'descuento_pago_porcentaje': float(venta.descuento_pago_porcentaje),
        'descuento_pago_monto': float(venta.descuento_pago_monto),
        'costo_envio': float(venta.costo_envio),
        'pagado': float(venta.monto_pagado),

        'pendiente': float(venta.saldo_pendiente),
        'saldo_a_favor': float(venta.saldo_a_favor),

        'estado': venta.estado_pago,
        
        'metodo_pago': venta.get_metodo_pago_display() if hasattr(venta, 'get_metodo_pago_display') else venta.metodo_pago,

        # Medio sugerido para registrar un pago posterior (se puede cambiar)
        'metodo_pago_codigo': venta.metodo_pago,

        'metodo_entrega': venta.get_metodo_entrega_display() if hasattr(venta, 'get_metodo_entrega_display') else venta.metodo_entrega,

        'es_regalo': venta.es_regalo,
        'pagos': datos_pagos_venta_local(venta),

        'ticket_cambio_url': f'/pedidos/venta-local/{venta.id}/ticket-cambio/',

        'ticket_envio_url': f'/pedidos/venta-local/{venta.id}/ticket-envio/',
        'modificar_url': reverse('pedidos:modificar_venta_local', args=[venta.id]),
        'eliminar_url': reverse('pedidos:eliminar_venta_local', args=[venta.id]),

        # El ticket de envío solo tiene sentido si la venta se envía (no con retiro en el local)
        'tiene_envio': venta.metodo_entrega == 'envio',
        'tiene_cambios': venta.cambios.exists(),
        'tiene_notas_credito_activas': venta.notas_credito.filter(estado__in=('vigente', 'usada')).exists(),

        'direccion': venta.direccion_texto,
        'direccion_actual': venta.direccion_efectiva,
        
        'productos': []

    }

    for item in items:

        data['productos'].append({

            'id': item.id,
            'producto_id': item.producto_id,
            'variante_id': item.variante_id,

            'producto': item.producto.nombre,

            'talle': item.variante.talle.nombre,

            'color': item.color,

            'color_nombre': color_item_venta(item),

            'cantidad': item.cantidad,

            'precio_unitario': float(item.precio_unitario),

            # Lo que pagó por unidad con el descuento del medio de pago: es lo que vale en un cambio
            'precio_cambio': float(precio_con_descuento_pago(item.precio_unitario, venta.descuento_pago_porcentaje)),

            'subtotal': float(item.subtotal),

            # Unidades que todavía se pueden cambiar (lo comprado menos lo ya cambiado)
            'cambiables': unidades_cambiables_venta(item),

        })

    # Cambios registrados de la venta y notas de crédito que generaron
    data['cambio_url'] = reverse('pedidos:registrar_cambio_venta_local', args=[venta.id])
    data['cambios'] = [historial_cambio_venta(cambio) for cambio in venta.cambios.select_related(
        'producto_devuelto', 'variante_devuelta__talle', 'producto_entregado',
        'variante_entregada__talle', 'registrado_por',
    ).prefetch_related('lineas__producto', 'lineas__variante__talle').order_by('-fecha', '-id')]
    data['notas_credito'] = [
        {
            'id': nota.id,
            'fecha': timezone.localtime(nota.fecha_creacion).strftime('%d/%m/%Y'),
            'monto': float(nota.monto),
            'estado': nota.get_estado_display(),
            'estado_codigo': nota.estado,
            'motivo': nota.motivo,
        }
        for nota in venta.notas_credito.order_by('-fecha_creacion', '-id')
    ]
    data['historial_modificaciones'] = serializar_historial_modificaciones(venta.historial_modificaciones)

    return JsonResponse(data)


@admin_required
def modificar_venta_local(request, venta_id):
    """Modificación controlada de VentaLocal en 2 pasos (previsualizar y confirmar).
    - GET: catálogo de variantes con stock para el editor.
    - POST sin confirmar: valida y devuelve resumen económico y deltas de stock + operacion_id/estado_hash.
    - POST con confirmar=True: aplica atómicamente, ajusta stock y deuda y registra historial inmutable."""
    venta = get_object_or_404(VentaLocal.objects.filter(eliminada=False), pk=venta_id)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'variantes': opciones_variantes_con_stock(),
            'opciones_flex': [
                {
                    'id': op.id,
                    'nombre': op.nombre,
                    'precio': float(op.costo_actual),
                    'texto_costo': op.texto_costo,
                    'zonas': op.zonas_lista,
                }
                for op in OpcionEnvioFlex.objects.filter(activo=True)
            ],
        })
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Método no permitido.'}, status=405)

    try:
        datos = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        datos = None
    if not isinstance(datos, dict):
        return JsonResponse({'success': False, 'error': 'Formato de datos inválido.'}, status=400)

    if not datos.get('confirmar'):
        try:
            plan = preparar_modificacion_venta_local(venta, datos)
        except ValueError as error:
            return JsonResponse({'success': False, 'error': str(error)}, status=400)
        return JsonResponse({
            'success': True,
            'confirmado': False,
            'operacion_id': uuid.uuid4().hex,
            'estado_hash': plan['estado_hash'],
            'resumen': {
                'cambios_items': plan['cambios_detalle'],
                'direccion': {
                    'aplica_direccion': plan['direccion_plan']['aplica_direccion'],
                    'direccion_modificada': plan['direccion_plan']['direccion_modificada'],
                    'envio_modificado': plan['direccion_plan']['envio_modificado'],
                    'texto_anterior': plan['direccion_plan']['texto_anterior'],
                    'texto_nuevo': plan['direccion_plan']['texto_nuevo'],
                    'direccion_nueva': plan['direccion_plan']['direccion_nueva'],
                    'costo_envio_original': str(plan['direccion_plan']['costo_envio_original']),
                    'costo_envio_nuevo': str(plan['direccion_plan']['costo_envio_nuevo']),
                    'diferencia_envio': str(plan['direccion_plan']['diferencia_envio']),
                    'detalle_envio': plan['direccion_plan']['detalle_envio'],
                },
                'movimientos_stock': plan['movimientos_previstos'],
                'economico': serializar_resumen_economico(plan['economico']),
                'subtotal_nuevo': str(plan['subtotal_nuevo']),
                'costo_envio': str(plan['costo_envio_nuevo']),
                'descuento_pago_porcentaje': str(plan['descuento_pago_porcentaje']),
                'descuento_pago_monto': str(plan['descuento_pago_monto']),
            },
        })

    try:
        resultado = confirmar_modificacion_venta_local(venta.pk, datos, request.user)
    except ConflictoConcurrenciaError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=409)
    except ValueError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=400)
    except Exception:
        logger.exception('Error inesperado al modificar la venta local %s', venta.pk)
        return JsonResponse(
            {'success': False, 'error': 'No pudimos modificar la venta local. Probá de nuevo.'},
            status=400,
        )

    return JsonResponse({
        'success': True,
        'confirmado': True,
        'duplicado': resultado['duplicado'],
        'mensaje': (
            'Esta modificación ya estaba registrada; no se aplicó de nuevo.'
            if resultado['duplicado']
            else 'Venta local modificada y stock actualizado correctamente.'
        ),
        **{k: v for k, v in resultado.items() if k != 'duplicado'},
    })


@admin_required
@require_POST
def eliminar_venta_local(request, venta_id):
    """Eliminación lógica exclusiva de VentaLocal con restitución exacta de stock en 2 pasos.
    - POST sin confirmar: valida elegibilidad fail-closed y devuelve resumen exacto de stock a restituir,
      deuda a descontar y pagos asociados a conciliar.
    - POST con confirmar=True: ejecuta restitución, conciliación de pagos y borrado lógico atómicamente."""
    venta = VentaLocal.all_objects.filter(pk=venta_id).first()
    if not venta:
        return JsonResponse({'success': False, 'error': 'Venta local no encontrada.'}, status=404)

    try:
        datos = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        datos = None
    if not isinstance(datos, dict):
        return JsonResponse({'success': False, 'error': 'Formato de datos inválido.'}, status=400)

    if not datos.get('confirmar'):
        try:
            plan = preparar_eliminacion_venta_local(venta, datos)
        except ValueError as error:
            return JsonResponse({'success': False, 'error': str(error)}, status=400)
        return JsonResponse({
            'success': True,
            'confirmado': False,
            'operacion_id': uuid.uuid4().hex,
            'estado_hash': plan['estado_hash'],
            'resumen': {
                'venta_id': venta.pk,
                'movimientos_stock': plan['movimientos_previstos'],
                'saldo_pendiente_a_descontar': str(plan['saldo_pendiente_a_descontar']),
                'monto_pagado': str(plan['monto_pagado']),
                'tiene_pagos': plan['tiene_pagos'],
                'pagos': plan['pagos'],
            },
        })

    try:
        resultado = confirmar_eliminacion_venta_local(venta.pk, datos, request.user)
    except ConflictoConcurrenciaError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=409)
    except ValueError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=400)
    except Exception:
        logger.exception('Error inesperado al eliminar la venta local %s', venta.pk)
        return JsonResponse(
            {'success': False, 'error': 'No pudimos eliminar la venta local. No se aplicaron cambios.'},
            status=400,
        )

    return JsonResponse({
        'success': True,
        'confirmado': True,
        'duplicado': resultado['duplicado'],
        'mensaje': (
            'Esta venta ya estaba eliminada; no se restituyó stock nuevamente.'
            if resultado['duplicado']
            else 'Venta eliminada y stock restituido correctamente.'
        ),
        **{k: v for k, v in resultado.items() if k != 'duplicado'},
    })


def datos_pagos_venta_local(venta):
    return [
        {
            'fecha': timezone.localtime(pago.fecha).strftime('%d/%m/%Y %H:%M'),
            'metodo_pago': pago.get_metodo_pago_display() or 'No especificado',
            'monto': float(pago.monto),
            'retencion_porcentaje': float(pago.retencion_porcentaje) if pago.retencion_porcentaje is not None else None,
            'retencion': float(pago.retencion) if pago.retencion is not None else None,
            'neto': float(pago.monto - pago.retencion) if pago.retencion is not None else None,
        }
        for pago in venta.pagos.order_by('fecha', 'pk')
    ]


def historial_cambio_venta(cambio):
    """Un cambio registrado para el detalle de la venta: sus prendas de cada lado. Los cambios
    anteriores a CambioLinea guardaban una sola prenda por lado en el propio Cambio."""
    lineas = list(cambio.lineas.all())
    if lineas:
        def prendas(lado):
            return [
                {'descripcion': describir_producto_cambio(l.producto, l.variante, l.color), 'cantidad': l.cantidad}
                for l in lineas if l.lado == lado
            ]
        devueltos, entregados = prendas('devuelto'), prendas('entregado')
    else:
        devueltos = [{
            'descripcion': describir_producto_cambio(cambio.producto_devuelto, cambio.variante_devuelta, cambio.color_devuelto),
            'cantidad': cambio.cantidad_devuelta,
        }]
        entregados = [{
            'descripcion': describir_producto_cambio(cambio.producto_entregado, cambio.variante_entregada, cambio.color_entregado),
            'cantidad': cambio.cantidad_entregada,
        }]
    return {
        'fecha': timezone.localtime(cambio.fecha).strftime('%d/%m/%Y %H:%M'),
        'devueltos': devueltos,
        'entregados': entregados,
        'diferencia': float(cambio.diferencia) if cambio.diferencia is not None else None,
        'usuario': (
            (cambio.registrado_por.get_full_name() or cambio.registrado_por.username)
            if cambio.registrado_por else ''
        ),
        'motivo': cambio.motivo,
    }


def contexto_ticket_venta(venta):
    items = venta.items.select_related(
        'producto',
        'variante',
        'variante__talle'
    ).prefetch_related('variante__colores')
    fecha = timezone.localtime(venta.created_at)
    items_ticket = []
    for item in items:
        color_mostrar = item.color
        if color_mostrar and color_mostrar.startswith('#'):
            color_obj = item.variante.colores.filter(codigo_hex__iexact=color_mostrar).first()
            if color_obj:
                color_mostrar = color_obj.nombre
            else:
                color_mostrar = None
        if not color_mostrar:
            color_mostrar = ', '.join(
                color.nombre for color in item.variante.colores.all()
            ) or '-'
        items_ticket.append({
            'producto': item.producto.nombre,
            'color': color_mostrar,
            'talle': item.variante.talle.nombre,
            'precio': formato_pesos(item.precio_unitario),
            'cantidad': item.cantidad,
            'subtotal': formato_pesos(item.subtotal),
        })
    costo_envio = venta.costo_envio if venta.metodo_entrega == 'envio' else Decimal('0')

    return {
        'venta': venta,
        'items': items_ticket,
        'fecha_ticket': fecha.strftime('%d/%m/%Y - %H:%M'),
        'orden': str(venta.id).zfill(5),
        'cliente_nombre': f'{venta.cliente.user.first_name} {venta.cliente.user.last_name}'.strip(),
        'telefono': venta.cliente.telefono,
        # El total de la venta incluye el envío: el subtotal es solo lo de los productos
        'subtotal': formato_pesos(venta.total + venta.descuento_pago_monto - costo_envio),
        'descuento_pago_porcentaje': venta.descuento_pago_porcentaje,
        'descuento_pago': formato_pesos(venta.descuento_pago_monto),
        'descuento': formato_pesos(0),
        'descuento_porcentaje': 0,
        'total': formato_pesos(venta.total),
        'costo_envio': formato_pesos(costo_envio),
        'tiene_envio': costo_envio > 0,
        'metodo_pago': venta.get_metodo_pago_display(),
        'es_regalo': venta.es_regalo,
        # Si la venta tiene dirección propia editada, el ticket imprime esa sin tocar users.Direccion
        'direccion': None if venta.tiene_direccion_propia else venta.direccion,
        'pedido_direccion_texto': venta.direccion_texto,
    }


def contexto_ticket_pedido(pedido):
    items = pedido.items.select_related(
        'variante',
        'variante__producto',
        'variante__talle',
    ).prefetch_related('variante__colores')
    fecha = timezone.localtime(pedido.created_at)
    items_ticket = []

    for item in items:
        color_mostrar = item.color_nombre
        if color_mostrar and color_mostrar.startswith('#'):
            color_obj = item.variante.colores.filter(codigo_hex__iexact=color_mostrar).first()
            if color_obj:
                color_mostrar = color_obj.nombre
            else:
                color_mostrar = None
        if not color_mostrar:
            color_mostrar = ', '.join(
                color.nombre for color in item.variante.colores.all()
            ) or '-'
        items_ticket.append({
            'producto': item.variante.producto.nombre,
            'color': color_mostrar,
            'talle': item.variante.talle.nombre if item.variante.talle else 'Sin talle',
            'precio': formato_pesos(item.precio_unitario),
            'cantidad': item.cantidad,
            'subtotal': formato_pesos(item.precio_total),
        })

    pago = getattr(pedido, 'pago', None)

    return {
        'pedido': pedido,
        'items': items_ticket,
        'fecha_ticket': fecha.strftime('%d/%m/%Y - %H:%M'),
        'orden': str(pedido.id).zfill(5),
        'cliente_nombre': f'{pedido.cliente.user.first_name} {pedido.cliente.user.last_name}'.strip() or pedido.cliente.user.username,
        'telefono': pedido.cliente.telefono,
        'subtotal': formato_pesos(pedido.total - pedido.costo_envio + pedido.descuento_monto + pedido.descuento_pago_monto),
        'descuento_pago_porcentaje': pedido.descuento_pago_porcentaje,
        'descuento_pago': formato_pesos(pedido.descuento_pago_monto),
        'descuento': formato_pesos(pedido.descuento_monto),
        'descuento_porcentaje': pedido.descuento_porcentaje,
        'total': formato_pesos(pedido.total),
        'costo_envio': formato_pesos(pedido.costo_envio),
        'tiene_envio': (pedido.costo_envio or 0) > 0,
        'metodo_pago': pago.metodo if pago else (pedido.get_metodo_pago_display() if pedido.metodo_pago else 'Mercado Pago'),
        'es_regalo': pedido.es_regalo,
        # Si el admin editó la dirección del pedido, esa es la que se imprime
        'direccion': None if direccion_editada(pedido) else pedido.direccion,
        'pedido_direccion_texto': direccion_editada(pedido) or pedido.calle_numero or '',
    }


@admin_required
def ticket_cambio_venta_local(request, venta_id):
    venta = get_object_or_404(
        VentaLocal.objects.filter(eliminada=False).select_related(
            'cliente',
            'cliente__user',
            'direccion'
        ).prefetch_related('items'),
        id=venta_id
    )

    return render(
        request,
        'pedidos/ticket_cambio_venta.html',
        contexto_ticket_venta(venta)
    )


@admin_required
def ticket_envio_venta_local(request, venta_id):
    venta = get_object_or_404(
        VentaLocal.objects.filter(eliminada=False).select_related(
            'cliente',
            'cliente__user',
            'direccion'
        ).prefetch_related('items'),
        id=venta_id
    )

    return render(
        request,
        'pedidos/ticket_envio_venta.html',
        contexto_ticket_venta(venta)
    )


@admin_required
def ticket_cambio_pedido(request, pedido_id):
    pedido = get_object_or_404(
        Pedido.objects.select_related(
            'cliente',
            'cliente__user',
            'direccion',
        ).prefetch_related('items'),
        id=pedido_id
    )

    return render(
        request,
        'pedidos/ticket_cambio_venta.html',
        contexto_ticket_pedido(pedido)
    )


@admin_required
def ticket_envio_pedido(request, pedido_id):
    pedido = get_object_or_404(
        Pedido.objects.select_related(
            'cliente',
            'cliente__user',
            'direccion',
        ).prefetch_related('items'),
        id=pedido_id
    )

    return render(
        request,
        'pedidos/ticket_envio_venta.html',
        contexto_ticket_pedido(pedido)
    )


@require_POST
@admin_required
def registrar_pago_venta(request, venta_id):

    venta = get_object_or_404(
        VentaLocal.objects.filter(eliminada=False),
        id=venta_id
    )

    try:
        data = json.loads(request.body)
    except (json.JSONDecodeError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    monto = leer_monto(data.get('monto'))
    # Medio de este cobro (define su retención). Sin dato (pantalla abierta antes de esta versión)
    # se usa el medio con el que se registró la venta.
    metodo_pago = data.get('metodo_pago') or venta.metodo_pago

    if monto is None or monto <= 0:
        return JsonResponse({'success': False, 'error': 'Ingresá un monto mayor a 0.'}, status=400)

    if metodo_pago not in METODOS_PAGO_PRESENCIAL:
        return JsonResponse({'success': False, 'error': 'Elegí el medio de pago del cobro.'}, status=400)

    # Venta bloqueada: dos cobros a la vez no superan el saldo ni suman la retención de más
    with transaction.atomic():
        venta = VentaLocal.all_objects.select_for_update().get(pk=venta.pk)
        if venta.eliminada:
            return JsonResponse({'success': False, 'error': 'Esta venta fue eliminada.'}, status=400)
        saldo_actual = venta.total - venta.monto_pagado

        if saldo_actual <= 0:
            return JsonResponse({'success': False, 'error': 'Esta venta no tiene saldo pendiente.'}, status=400)

        if monto > saldo_actual:
            return JsonResponse({
                'success': False,
                'error': f'El monto no puede superar el saldo pendiente ({pesos(saldo_actual)}).'
            }, status=400)

        venta.monto_pagado += monto

        venta.saldo_pendiente = (
            venta.total - venta.monto_pagado
        )

        if venta.cliente_id:
            cliente = venta.cliente
            cliente.deuda_total = max(Decimal('0.00'), cliente.deuda_total - monto)
            cliente.save(update_fields=['deuda_total'])

        if venta.saldo_pendiente <= 0:

            venta.saldo_pendiente = 0

            venta.estado_pago = 'PAGADO'

        # Retención estimada de este cobro, con el % de su medio
        porcentaje_retencion, retencion_cobro = datos_retencion_cobro(monto, metodo_pago)
        venta.retencion = (venta.retencion or Decimal('0.00')) + retencion_cobro

        venta.save()

        PagoVentaLocal.objects.create(

            venta=venta,

            monto=monto,

            metodo_pago=metodo_pago,

            retencion=retencion_cobro,
            retencion_porcentaje=porcentaje_retencion,
            retencion_origen='al_cobrar',
        )

    items = venta.items.all()

    html = f"""
    <div class="mb-3">

        <div class="d-flex justify-content-between">

            <span>Total</span>

            <span class="fw-bold">
                {pesos(venta.total)}
            </span>

        </div>

        <div class="d-flex justify-content-between">

            <span>Pagado</span>

            <span class="fw-bold text-success">
                {pesos(venta.monto_pagado)}
            </span>

        </div>

        <div class="d-flex justify-content-between">

            <span>Pendiente</span>

            <span class="fw-bold text-danger">
                {pesos(venta.saldo_pendiente)}
            </span>

        </div>

    </div>
    """

    return JsonResponse({

        'success': True,

        'html': html,

        'estado': venta.estado_pago,
        'pagos': datos_pagos_venta_local(venta),
    })


@require_POST
@admin_required
def registrar_pago_pedido(request, pedido_id):
    pedido = get_object_or_404(Pedido, id=pedido_id)
    try:
        data = json.loads(request.body or b'{}')
    except (ValueError, TypeError):
        return JsonResponse({'success': False, 'error': 'No pudimos leer el pago. Probá de nuevo.'}, status=400)

    monto = leer_monto(data.get('monto'))
    metodo_pago = data.get('metodo_pago', 'efectivo')
    observaciones = data.get('observaciones', '')

    if pedido.estado in ('cancelado', 'rechazado', 'vencido'):
        return JsonResponse({
            'success': False,
            'error': f'No se pueden registrar pagos en un pedido {pedido.get_estado_display().lower()}.'
        })

    if monto is None or monto <= 0:
        return JsonResponse({'success': False, 'error': 'Ingresá un monto mayor a 0.'})

    if metodo_pago not in dict(PagoPedido.METODOS_PAGO):
        return JsonResponse({'success': False, 'error': 'Elegí un medio de pago válido.'})

    saldo_pendiente = pedido.total - pedido.monto_pagado
    if saldo_pendiente <= 0:
        return JsonResponse({'success': False, 'error': 'Este pedido ya está pagado.'})
    # Si paga de más se registra el saldo y se avisa el vuelto (antes se recortaba sin avisar)
    vuelto = Decimal('0.00')
    if monto > saldo_pendiente:
        vuelto = monto - saldo_pendiente
        monto = saldo_pendiente

    with transaction.atomic():
        # Fila bloqueada y releída: dos pagos registrados a la vez no se pisan
        pedido = Pedido.objects.select_for_update().get(pk=pedido.pk)
        saldo_pendiente = pedido.total - pedido.monto_pagado
        if saldo_pendiente <= 0:
            return JsonResponse({'success': False, 'error': 'Este pedido ya está pagado.'})
        if monto > saldo_pendiente:
            vuelto += monto - saldo_pendiente
            monto = saldo_pendiente
        pedido.monto_pagado += monto
        pedido.deuda = pedido.total - pedido.monto_pagado

        if pedido.deuda <= 0:
            pedido.deuda = 0
            # Preservar el medio original si ya existe pago online de Mercado Pago o descuento histórico por medio de pago
            if not Pago.objects.filter(pedido=pedido).exists() and not (pedido.descuento_pago_porcentaje or 0):
                pedido.metodo_pago = metodo_pago

            # Un pedido pendiente que queda saldado pasa a "Pago aceptado". Sus unidades ya están
            # reservadas desde el checkout (solo se descuentan si es un pendiente anterior a la
            # reserva). Nunca se marca "Entregado" por un pago.
            if pedido.estado == 'pendiente':
                try:
                    descontar_stock_pedido(pedido)
                except ValueError as error:
                    transaction.set_rollback(True)
                    return JsonResponse({'success': False, 'error': str(error)})
                pedido.estado = 'aceptado'

        pedido.save()

        # Retención estimada sobre lo cobrado (ya sin vuelto) con el % del medio de este cobro.
        # No toca monto_pagado ni deuda: solo baja el neto del negocio.
        porcentaje_retencion, retencion_cobro = datos_retencion_cobro(monto, metodo_pago)
        PagoPedido.objects.create(
            pedido=pedido,
            monto=monto,
            metodo_pago=metodo_pago,
            observaciones=observaciones,
            retencion_porcentaje=porcentaje_retencion,
            retencion=retencion_cobro,
            retencion_origen='al_cobrar',
        )

    pagos = pedido.pagos_registrados.all()
    pagos_html = ""
    for p in pagos:
        retencion_html = ''
        if p.retencion:
            retencion_html = (
                f'<div class="pago-retencion">Retención ({p.retencion_porcentaje.normalize():f}%): '
                f'−{pesos(p.retencion)} · Neto {pesos(p.neto)}</div>'
            )
        pagos_html += f"""
        <div class="pago-item">
            <div class="pago-fecha">{p.fecha.strftime('%d/%m/%Y %H:%M')}</div>
            <div class="pago-metodo">{p.get_metodo_pago_display()}</div>
            <div class="pago-monto">{pesos(p.monto)}</div>
            {retencion_html}
        </div>
        """

    return JsonResponse({
        'success': True,
        'monto_pagado': float(pedido.monto_pagado),
        'deuda': float(pedido.deuda),
        'pagado_completo': pedido.deuda == 0,
        'pagos_html': pagos_html,
        'mensaje': (
            f'Pago registrado: {pesos(monto)}. El monto superaba el saldo: vuelto {pesos(vuelto)}.'
            if vuelto > 0 else 'Pago registrado correctamente'
        ),
    })



@admin_required
def configurar_envios(request):
    from .forms import (
        OpcionEnvioFlexFormSet,
        ConfiguracionPaqueteFormSet,
    )
    from .models import OpcionEnvioFlex, ConfiguracionPaquete

    configuracion = ConfiguracionEnvio.actual()
    paquetes_qs = ConfiguracionPaquete.objects.all().order_by('id')

    if request.method == 'POST':
        form = ConfiguracionEnvioForm(
            request.POST,
            instance=configuracion,
        )
        formset = OpcionEnvioFlexFormSet(
            request.POST,
            prefix='flex',
        )
        paquetes_formset = ConfiguracionPaqueteFormSet(
            request.POST,
            queryset=paquetes_qs,
            prefix='paquetes',
        )

        if (
            form.is_valid()
            and formset.is_valid()
            and paquetes_formset.is_valid()
        ):
            form.save()
            formset.save()
            paquetes_formset.save()

            messages.success(
                request,
                'Configuración de envíos y paquetes actualizada correctamente.',
            )
            return redirect('pedidos:configurar_envios')

        for field, errors in form.errors.items():
            etiqueta = form.fields[field].label if field in form.fields else 'Configuración'
            messages.error(request, f'{etiqueta}: {errors[0]}')

        for flex_form in formset.forms:
            if not flex_form.errors:
                continue
            opcion = (
                flex_form.instance.nombre
                if flex_form.instance.pk
                else 'Nueva opción'
            )
            for field, errors in flex_form.errors.items():
                etiqueta = flex_form.fields[field].label if field in flex_form.fields else ''
                messages.error(
                    request,
                    f'{opcion} · {etiqueta}: {errors[0]}'
                    if etiqueta else f'{opcion}: {errors[0]}',
                )

        for error in formset.non_form_errors():
            messages.error(
                request,
                'Hay dos opciones Flex con el mismo nombre.'
                if 'duplicada' in error else error,
            )

        for paquete_form in paquetes_formset.forms:
            if paquete_form.errors:
                nombre = paquete_form.instance.get_tamano_display()
                for field, errors in paquete_form.errors.items():
                    etiqueta = (
                        paquete_form.fields[field].label
                        if field in paquete_form.fields
                        else field
                    )
                    messages.error(
                        request,
                        f'Paquete {nombre} · {etiqueta}: {errors[0]}',
                    )
    else:
        form = ConfiguracionEnvioForm(instance=configuracion)
        formset = OpcionEnvioFlexFormSet(
            queryset=OpcionEnvioFlex.objects.all(),
            prefix='flex',
        )
        paquetes_formset = ConfiguracionPaqueteFormSet(
            queryset=paquetes_qs,
            prefix='paquetes',
        )

    return render(request, 'pedidos/configurar_envios.html', {
        'form': form,
        'formset': formset,
        'paquetes_formset': paquetes_formset,
        'configuracion': configuracion,
        'opciones_flex': OpcionEnvioFlex.objects.filter(activo=True),
    })



def leer_porcentaje(valor):
    """Porcentaje ingresado por el usuario (0 a 100, admite coma). None si no es válido; vacío cuenta como 0."""
    if not str(valor or '').strip():
        return Decimal('0')
    porcentaje = leer_monto(valor)
    if porcentaje is None or not (0 <= porcentaje <= 100):
        return None
    return porcentaje


CUOTAS_MAXIMAS = 60


@admin_required
def configurar_pagos(request):
    configuracion = ConfiguracionPago.actual()
    planes_cuotas = configuracion.planes_cuotas.all()
    retencion_tarjeta = configuracion.retencion_tarjeta_porcentaje or Decimal('0')
    retencion_mp_presencial = configuracion.retencion_mercado_pago_presencial_porcentaje or Decimal('0')
    errores = []

    if request.method == 'POST':
        form = ConfiguracionPagoForm(request.POST, instance=configuracion)

        # Se valida todo antes de guardar: si algo está mal no se toca nada (antes se borraban los planes y
        # un error a mitad de camino dejaba la configuración sin planes de cuotas)
        retencion_tarjeta = request.POST.get('retencion_tarjeta_porcentaje', '')
        retencion_tarjeta_valor = leer_porcentaje(retencion_tarjeta)
        if retencion_tarjeta_valor is None:
            errores.append('La retención por tarjeta/posnet tiene que ser un porcentaje entre 0 y 100.')
        retencion_mp_presencial = request.POST.get('retencion_mercado_pago_presencial_porcentaje', '')
        retencion_mp_presencial_valor = leer_porcentaje(retencion_mp_presencial)
        if retencion_mp_presencial_valor is None:
            errores.append('La retención de Mercado Pago en el local tiene que ser un porcentaje entre 0 y 100.')

        cuotas = request.POST.getlist('cuotas[]')
        retenciones = request.POST.getlist('retencion_porcentaje[]')
        sin_interes_values = request.POST.getlist('sin_interes[]')
        activos = request.POST.getlist('activo[]')
        planes_cuotas = []
        planes_validos = []
        cuotas_vistas = set()
        for index, cuotas_value in enumerate(cuotas):
            numero = index + 1
            retencion_value = retenciones[index] if index < len(retenciones) else ''
            plan = {
                'cuotas': cuotas_value.strip(),
                'retencion_porcentaje': retencion_value.strip(),
                'sin_interes': str(index) in sin_interes_values,
                'activo': str(index) in activos,
            }
            planes_cuotas.append(plan)

            texto_cuotas = plan['cuotas']
            if not texto_cuotas:
                errores.append(f'Plan {numero}: completá la cantidad de cuotas o quitá la fila.')
                continue
            if not texto_cuotas.isdigit() or not (1 <= int(texto_cuotas) <= CUOTAS_MAXIMAS):
                errores.append(f'Plan {numero}: la cantidad de cuotas tiene que ser un número entero entre 1 y {CUOTAS_MAXIMAS}.')
                continue
            cuotas_int = int(texto_cuotas)
            if cuotas_int in cuotas_vistas:
                errores.append(f'Hay más de un plan de {cuotas_int} cuotas.')
                continue
            cuotas_vistas.add(cuotas_int)

            retencion_porcentaje = leer_porcentaje(retencion_value)
            if retencion_porcentaje is None:
                errores.append(f'Plan {numero}: la retención tiene que ser un porcentaje entre 0 y 100.')
                continue
            planes_validos.append(PlanCuotasMercadoPago(
                configuracion=configuracion,
                cuotas=cuotas_int,
                retencion_porcentaje=retencion_porcentaje,
                sin_interes=plan['sin_interes'],
                activo=plan['activo'],
                orden=index,
            ))

        if form.is_valid() and not errores:
            with transaction.atomic():
                configuracion = form.save(commit=False)
                configuracion.retencion_tarjeta_porcentaje = retencion_tarjeta_valor
                configuracion.retencion_mercado_pago_presencial_porcentaje = retencion_mp_presencial_valor
                configuracion.save()
                configuracion.planes_cuotas.all().delete()
                PlanCuotasMercadoPago.objects.bulk_create(planes_validos)

            messages.success(request, 'Configuracion de pagos actualizada.')
            return redirect('pedidos:configurar_pagos')
    else:
        form = ConfiguracionPagoForm(instance=configuracion)

    return render(request, 'pedidos/configurar_pagos.html', {
        'form': form,
        'configuracion': configuracion,
        'planes_cuotas': planes_cuotas,
        'retencion_tarjeta': retencion_tarjeta,
        'retencion_mp_presencial': retencion_mp_presencial,
        'errores': errores,
    })


@admin_required
def registrar_cambio(request, pedido_id):
    """Registra un cambio de producto en un pedido y actualiza el stock."""
    from productos.models import Variante

    pedido = get_object_or_404(Pedido, pk=pedido_id)

    if request.method == 'POST':
        if pedido.estado not in Pedido.ESTADOS_CON_STOCK_DESCONTADO:
            messages.error(request, 'Solo se pueden registrar cambios en pedidos confirmados (pago aceptado en adelante).')
            return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

        # Devuelto: id del ítem del pedido. Entregado: "<variante_id>|<color>" (color vacío si el talle no usa stock por color)
        item_devuelto = pedido.items.select_related('variante__producto', 'variante__talle').filter(
            id=request.POST.get('item_devuelto') or None
        ).first()
        variante_entregada_id, _, color_entregado = (request.POST.get('variante_entregada') or '').partition('|')
        motivo = request.POST.get('motivo', '')

        if item_devuelto and variante_entregada_id:
            variante_devuelta = item_devuelto.variante
            variante_entregada = get_object_or_404(Variante.objects.select_related('producto', 'talle'), pk=variante_entregada_id)

            if unidades_cambiables(item_devuelto) <= 0:
                messages.error(
                    request,
                    f'Ya se cambiaron o devolvieron todas las unidades compradas de {variante_devuelta.producto.nombre} '
                    f'(talle {variante_devuelta.talle.nombre}).'
                )
                return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

            # Diferencia de precio: lo que vale hoy lo entregado contra lo que se pagó por lo devuelto,
            # los dos con el descuento del medio de pago del pedido (transferencia, efectivo)
            porcentaje = pedido.descuento_pago_porcentaje or Decimal('0')
            diferencia = (
                precio_con_descuento_pago(precio_unitario_vigente(variante_entregada), porcentaje)
                - precio_con_descuento_pago(item_devuelto.precio_unitario, porcentaje)
            )
            detalle_diferencia = ''

            try:
                with transaction.atomic():
                    # Restar stock al producto entregado (valida talle y color)
                    descontar_stock(variante_entregada, 1, color_entregado or None)

                    # Sumar stock al producto devuelto, en el color que se había vendido
                    reponer_stock(variante_devuelta, 1, item_devuelto.color_nombre)

                    if diferencia > 0:
                        # El cliente tiene que abonar la diferencia: se suma al total y al saldo del pedido
                        pedido.total += diferencia
                        pedido.deuda = max(pedido.total - pedido.monto_pagado, Decimal('0.00'))
                        pedido.save(update_fields=['total', 'deuda'])
                        detalle_diferencia = f' El cliente debe abonar {pesos(diferencia)} de diferencia (quedó en el saldo del pedido).'
                    elif diferencia < 0:
                        # A favor del cliente: queda como nota de crédito vigente
                        NotaCredito.objects.create(
                            pedido=pedido,
                            monto=-diferencia,
                            motivo=f'Diferencia a favor por cambio de {variante_devuelta.producto.nombre} por {variante_entregada.producto.nombre}',
                        )
                        detalle_diferencia = f' Se generó una nota de crédito por {pesos(-diferencia)} a favor del cliente.'

                    # Crear registro de cambio
                    Cambio.objects.create(
                        pedido=pedido,
                        variante_devuelta=variante_devuelta,
                        producto_devuelto=variante_devuelta.producto,
                        variante_entregada=variante_entregada,
                        producto_entregado=variante_entregada.producto,
                        color_devuelto=item_devuelto.color_nombre or '',
                        color_entregado=color_entregado or '',
                        motivo=motivo,
                    )
            except ValueError as error:
                messages.error(request, str(error))
                return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

            messages.success(request, f'Cambio registrado y stock actualizado.{detalle_diferencia}')
        else:
            messages.error(request, 'Debes seleccionar el producto devuelto y el entregado.')

    return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)


def unidades_cambiables(pedido_item):
    return unidades_devolvibles(pedido_item)


def color_item_venta(item):
    """Color de una línea de venta presencial por su nombre (las ventas viejas guardaban el hex)."""
    color = (item.color or '').strip()
    if color.startswith('#'):
        encontrado = item.variante.colores.filter(codigo_hex__iexact=color).first()
        return encontrado.nombre if encontrado else ''
    return color


def unidades_cambiables_venta(item):
    """Unidades de ese talle y color que el cliente todavía puede cambiar en la venta presencial:
    las compradas (sumando las líneas iguales de la venta) menos las ya cambiadas."""
    color = color_item_venta(item)
    compradas = sum(
        linea.cantidad
        for linea in item.venta.items.select_related('variante').filter(variante_id=item.variante_id)
        if color_item_venta(linea).lower() == color.lower()
    )
    # Cambios anteriores (una prenda por cambio, en el propio Cambio) y actuales (CambioLinea)
    cambiadas = Cambio.objects.filter(
        venta_local_id=item.venta_id,
        variante_devuelta_id=item.variante_id,
        color_devuelto__iexact=color,
    ).aggregate(total=Sum('cantidad_devuelta'))['total'] or 0
    cambiadas += CambioLinea.objects.filter(
        cambio__venta_local_id=item.venta_id,
        lado='devuelto',
        variante_id=item.variante_id,
        color__iexact=color,
    ).aggregate(total=Sum('cantidad'))['total'] or 0
    return max(compradas - cambiadas, 0)


def leer_cantidad(valor):
    """Cantidad entera mayor a cero, o None."""
    try:
        cantidad = int(str(valor).strip())
    except (TypeError, ValueError):
        return None
    return cantidad if cantidad >= 1 else None


MAXIMO_LINEAS_CAMBIO = 30


def precio_con_descuento_pago(precio, porcentaje):
    """Precio unitario con el descuento del medio de pago de la compra original (transferencia,
    efectivo). Con tarjeta o Mercado Pago el porcentaje es 0 y queda el precio de lista."""
    porcentaje = Decimal(str(porcentaje or 0))
    return monto_decimal(Decimal(str(precio)) * (Decimal('100') - porcentaje) / Decimal('100'))


def lineas_pedidas_cambio(datos, lista, campo, campo_cantidad):
    """Prendas pedidas de un lado del cambio: la lista nueva ([{campo, cantidad}]) o, si no viene,
    los campos sueltos de una sola prenda que mandaban las pantallas anteriores."""
    lineas = datos.get(lista)
    if lineas is None:
        lineas = [{campo: datos.get(campo), 'cantidad': datos.get(campo_cantidad)}] if datos.get(campo) else []
    if not isinstance(lineas, list) or not all(isinstance(linea, dict) for linea in lineas):
        raise ValueError('Formato de datos inválido.')
    if len(lineas) > MAXIMO_LINEAS_CAMBIO:
        raise ValueError(f'Se pueden cargar hasta {MAXIMO_LINEAS_CAMBIO} prendas de cada lado.')
    return lineas


def preparar_cambio_venta(venta, datos):
    """Valida un cambio de la venta presencial y calcula sus importes en el servidor: los precios
    nunca vienen del navegador y lo devuelto tiene que ser de esta venta. Puede haber varias prendas
    de cada lado (deja un short y se lleva dos remeras). Todo va con el descuento del medio de pago
    de la venta original: lo devuelto a lo que se pagó y lo entregado al precio de hoy.
    No guarda nada. Lanza ValueError con un mensaje para mostrar."""
    porcentaje = venta.descuento_pago_porcentaje or Decimal('0')

    # Lo que devuelve: ítems de esta venta (las líneas repetidas del mismo ítem se suman)
    devueltos = {}
    for linea in lineas_pedidas_cambio(datos, 'devueltos', 'item_id', 'cantidad_devuelta'):
        item_id = str(linea.get('item_id') or '').strip()
        item = venta.items.select_related('producto', 'variante__producto', 'variante__talle').filter(
            id=item_id if item_id.isdigit() else None
        ).first()
        if not item:
            raise ValueError('Elegí un producto de esta venta para devolver.')
        cantidad = leer_cantidad(linea.get('cantidad'))
        if not cantidad:
            raise ValueError('Las cantidades tienen que ser números enteros mayores a cero.')
        if item.id in devueltos:
            devueltos[item.id]['cantidad'] += cantidad
        else:
            devueltos[item.id] = {
                'item': item,
                'producto': item.producto,
                'variante': item.variante,
                'color': color_item_venta(item),
                'cantidad': cantidad,
                'precio_lista': monto_decimal(item.precio_unitario),
                'precio': precio_con_descuento_pago(item.precio_unitario, porcentaje),
            }
    if not devueltos:
        raise ValueError('Elegí un producto de esta venta para devolver.')

    # Las unidades cambiables se cuentan por talle y color (pueden venir de varias líneas de la venta)
    por_talle_color = {}
    for devuelto in devueltos.values():
        clave = (devuelto['variante'].id, devuelto['color'].lower())
        grupo = por_talle_color.setdefault(clave, {'item': devuelto['item'], 'cantidad': 0})
        grupo['cantidad'] += devuelto['cantidad']
    for grupo in por_talle_color.values():
        cambiables = unidades_cambiables_venta(grupo['item'])
        if grupo['cantidad'] > cambiables:
            item = grupo['item']
            raise ValueError(
                f'De {item.producto.nombre} (talle {item.variante.talle.nombre}) se pueden cambiar como '
                f'máximo {cambiables} unidad(es).'
            )

    # Lo que se lleva: "<variante_id>|<color>" (color vacío si el talle no usa stock por color)
    pedidos_entregados = {}
    for linea in lineas_pedidas_cambio(datos, 'entregados', 'variante_entregada', 'cantidad_entregada'):
        variante_id, _, color_pedido = str(linea.get('variante_entregada') or '').partition('|')
        variante = Variante.objects.select_related('producto', 'talle').filter(
            pk=variante_id if variante_id.isdigit() else None,
            activa=True,
            producto__archivado=False,
            producto__activo=True,
        ).first()
        if not variante:
            raise ValueError('Elegí el producto que se lleva el cliente.')
        cantidad = leer_cantidad(linea.get('cantidad'))
        if not cantidad:
            raise ValueError('Las cantidades tienen que ser números enteros mayores a cero.')
        clave = (variante.id, color_pedido.strip().lower())
        if clave in pedidos_entregados:
            pedidos_entregados[clave]['cantidad'] += cantidad
        else:
            pedidos_entregados[clave] = {'variante': variante, 'color_pedido': color_pedido.strip(), 'cantidad': cantidad}
    if not pedidos_entregados:
        raise ValueError('Elegí el producto que se lleva el cliente.')

    entregados = []
    for pedido in pedidos_entregados.values():
        variante = pedido['variante']
        variante_color = validar_stock(variante, pedido['cantidad'], pedido['color_pedido'] or None)
        precio_lista = monto_decimal(precio_unitario_vigente(variante))
        entregados.append({
            'producto': variante.producto,
            'variante': variante,
            'color': variante_color.color.nombre if variante_color else '',
            'cantidad': pedido['cantidad'],
            'precio_lista': precio_lista,
            'precio': precio_con_descuento_pago(precio_lista, porcentaje),
        })

    devueltos = list(devueltos.values())
    total_devuelto = sum((d['precio'] * d['cantidad'] for d in devueltos), Decimal('0.00'))
    total_entregado = sum((e['precio'] * e['cantidad'] for e in entregados), Decimal('0.00'))
    return {
        'devueltos': devueltos,
        'entregados': entregados,
        'porcentaje': porcentaje,
        'total_devuelto': total_devuelto,
        'total_entregado': total_entregado,
        'diferencia': total_entregado - total_devuelto,
        'motivo': str(datos.get('motivo') or '').strip()[:500],
    }


def describir_producto_cambio(producto, variante, color):
    nombre = producto.nombre if producto else 'Producto eliminado'
    talle = f' · Talle {variante.talle.nombre}' if variante else ''
    return f'{nombre}{talle}{f" · {color}" if color else ""}'


def detalle_diferencia_cambio(diferencia, registrado=False):
    if diferencia > 0:
        if registrado:
            return f'El cliente debe abonar {pesos(diferencia)} de diferencia: quedó en el saldo pendiente de la venta.'
        return f'El cliente abona {pesos(diferencia)} de diferencia: se suma al saldo pendiente de la venta.'
    if diferencia < 0:
        verbo = 'Se generó' if registrado else 'Se genera'
        return f'{verbo} una nota de crédito por {pesos(-diferencia)} a favor del cliente.'
    return 'Sin diferencia de precio.'


def texto_descuento_cambio(venta, porcentaje):
    """Aclaración de por qué los precios del cambio no son los de lista (vacía si no hay descuento)."""
    if not porcentaje:
        return ''
    medio = venta.get_metodo_pago_display().lower()
    return (
        f'Precios con {porcentaje.normalize():f}% de descuento por {medio}, el medio de pago de la venta: '
        'lo que devuelve, a lo que pagó; lo que se lleva, al precio de hoy.'
    )


def resumen_cambio_venta(venta, cambio):
    def lado(linea):
        return {
            'descripcion': describir_producto_cambio(linea['producto'], linea['variante'], linea['color']),
            'cantidad': linea['cantidad'],
            'precio_lista': str(linea['precio_lista']),
            'precio_unitario': str(linea['precio']),
            'subtotal': str(linea['precio'] * linea['cantidad']),
        }

    diferencia = cambio['diferencia']
    return {
        'devueltos': [lado(linea) for linea in cambio['devueltos']],
        'entregados': [lado(linea) for linea in cambio['entregados']],
        'total_devuelto': str(cambio['total_devuelto']),
        'total_entregado': str(cambio['total_entregado']),
        'descuento_porcentaje': str(cambio['porcentaje']),
        'descuento_texto': texto_descuento_cambio(venta, cambio['porcentaje']),
        'diferencia': str(diferencia),
        'resultado': 'cobrar' if diferencia > 0 else ('nota_credito' if diferencia < 0 else 'sin_diferencia'),
        'detalle': detalle_diferencia_cambio(diferencia),
    }


@admin_required
def registrar_cambio_venta_local(request, venta_id):
    """Cambio de productos de una venta presencial.
    - GET: talles y colores con stock para elegir lo que se lleva el cliente.
    - POST (JSON) sin "confirmar": valida y devuelve el resumen calculado en el servidor.
    - POST con "confirmar" y el "operacion_id" del resumen: registra el cambio, devuelve lo
      cambiado al stock y descuenta lo entregado, todo o nada. Repetir la misma operación (doble
      clic, reenvío) no registra otro cambio."""
    venta = get_object_or_404(VentaLocal.objects.filter(eliminada=False), pk=venta_id)

    if request.method == 'GET':
        return JsonResponse({
            'success': True,
            'variantes': opciones_variantes_con_stock(),
            'opciones_flex': [
                {
                    'id': op.id,
                    'nombre': op.nombre,
                    'precio': float(op.costo_actual),
                    'texto_costo': op.texto_costo,
                    'zonas': op.zonas_lista,
                }
                for op in OpcionEnvioFlex.objects.filter(activo=True)
            ],
        })
    if request.method != 'POST':
        return JsonResponse({'success': False, 'error': 'Método no permitido.'}, status=405)

    try:
        datos = json.loads(request.body or b'{}')
    except (json.JSONDecodeError, ValueError):
        datos = None
    if not isinstance(datos, dict):
        return JsonResponse({'success': False, 'error': 'Formato de datos inválido.'}, status=400)

    if not datos.get('confirmar'):
        try:
            cambio = preparar_cambio_venta(venta, datos)
        except ValueError as error:
            return JsonResponse({'success': False, 'error': str(error)}, status=400)
        return JsonResponse({
            'success': True,
            'confirmado': False,
            'operacion_id': uuid.uuid4().hex,
            'resumen': resumen_cambio_venta(venta, cambio),
        })

    operacion_id = str(datos.get('operacion_id') or '').strip()
    if not re.fullmatch(r'[0-9a-f]{32}', operacion_id):
        return JsonResponse({'success': False, 'error': 'Revisá el cambio antes de confirmarlo.'}, status=400)

    respuesta_repetida = {
        'success': True,
        'confirmado': True,
        'duplicado': True,
        'mensaje': 'Este cambio ya estaba registrado; no se registró de nuevo.',
    }
    try:
        with transaction.atomic():
            # Venta bloqueada: dos confirmaciones a la vez se procesan de a una y la segunda ve el
            # cambio ya registrado y las unidades ya cambiadas
            venta = VentaLocal.all_objects.select_for_update().get(pk=venta.pk)
            if venta.eliminada:
                return JsonResponse({'success': False, 'error': 'Esta venta fue eliminada.'}, status=400)
            existente = Cambio.objects.filter(operacion_id=operacion_id).first()
            if existente:
                if existente.venta_local_id != venta.pk:
                    return JsonResponse({'success': False, 'error': 'Revisá el cambio antes de confirmarlo.'}, status=400)
                return JsonResponse(respuesta_repetida)

            cambio = preparar_cambio_venta(venta, datos)

            # Primero sale lo que se lleva el cliente (si no alcanza el stock de alguna prenda no se
            # registra nada) y después vuelve al stock lo devuelto, en su talle y color
            descontar_stock_lineas(
                (e['variante'], e['cantidad'], e['color'] or None) for e in cambio['entregados']
            )
            reponer_stock_lineas(
                (d['variante'], d['cantidad'], d['color'] or None) for d in cambio['devueltos']
            )

            diferencia = cambio['diferencia']
            if diferencia > 0:
                # A cobrar: se suma al total y al saldo de la venta, y a la deuda del cliente (se cobra
                # con "Registrar pago", igual que el saldo de una venta)
                venta.total += diferencia
                venta.saldo_pendiente = max(venta.total - venta.monto_pagado, Decimal('0.00'))
                venta.estado_pago = 'PARCIAL' if venta.saldo_pendiente > 0 else 'PAGADO'
                venta.save(update_fields=['total', 'saldo_pendiente', 'estado_pago'])
                Cliente.objects.filter(pk=venta.cliente_id).update(deuda_total=F('deuda_total') + diferencia)
            elif diferencia < 0:
                # A favor del cliente: nota de crédito vigente, igual que en los cambios online
                NotaCredito.objects.create(
                    venta_local=venta,
                    monto=-diferencia,
                    motivo=(
                        f'Diferencia a favor por cambio de '
                        f'{", ".join(d["producto"].nombre for d in cambio["devueltos"])} por '
                        f'{", ".join(e["producto"].nombre for e in cambio["entregados"])} (venta #{venta.id})'
                    ),
                )

            # Las prendas van en CambioLinea; el Cambio guarda el total de unidades de cada lado
            registro = Cambio.objects.create(
                venta_local=venta,
                cantidad_devuelta=sum(d['cantidad'] for d in cambio['devueltos']),
                cantidad_entregada=sum(e['cantidad'] for e in cambio['entregados']),
                motivo=cambio['motivo'],
                diferencia=diferencia,
                registrado_por=request.user,
                operacion_id=operacion_id,
            )
            CambioLinea.objects.bulk_create([
                CambioLinea(
                    cambio=registro,
                    lado=lado,
                    producto=linea['producto'],
                    variante=linea['variante'],
                    color=linea['color'],
                    cantidad=linea['cantidad'],
                    precio_lista=linea['precio_lista'],
                    precio_unitario=linea['precio'],
                )
                for lado, lineas in (('devuelto', cambio['devueltos']), ('entregado', cambio['entregados']))
                for linea in lineas
            ])
    except ValueError as error:
        return JsonResponse({'success': False, 'error': str(error)}, status=400)
    except IntegrityError:
        # La misma operación confirmada a la vez por otro request (índice único de operacion_id)
        if Cambio.objects.filter(operacion_id=operacion_id, venta_local_id=venta.pk).exists():
            return JsonResponse(respuesta_repetida)
        logger.exception('Error al registrar un cambio de la venta presencial %s', venta.pk)
        return JsonResponse({'success': False, 'error': 'No pudimos registrar el cambio. Probá de nuevo.'}, status=400)

    return JsonResponse({
        'success': True,
        'confirmado': True,
        'mensaje': f'Cambio registrado y stock actualizado. {detalle_diferencia_cambio(diferencia, registrado=True)}',
    })


@admin_required
@require_POST
def crear_nota_credito(request, pedido_id):
    """Crea una nota de crédito para un pedido confirmado; opcionalmente devuelve unidades al stock."""
    pedido = get_object_or_404(Pedido, pk=pedido_id)

    if pedido.estado not in Pedido.ESTADOS_CON_STOCK_DESCONTADO:
        messages.error(request, 'Solo se pueden emitir notas de crédito sobre pedidos confirmados (pago aceptado en adelante).')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    monto = request.POST.get('monto')
    motivo = request.POST.get('motivo', '')

    if not monto:
        messages.error(request, 'Debes ingresar un monto.')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    try:
        monto_nota = Decimal(str(monto).strip().replace(',', '.'))
    except (InvalidOperation, ValueError):
        monto_nota = None

    if monto_nota is None or not monto_nota.is_finite():
        messages.error(request, 'Monto inválido.')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)
    if monto_nota <= 0:
        messages.error(request, 'El monto debe ser mayor a 0.')
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    ya_acreditado = pedido.notas_credito.exclude(estado='anulada').aggregate(total=Sum('monto'))['total'] or Decimal('0.00')
    disponible = max(Decimal('0.00'), pedido.total - ya_acreditado)
    if monto_nota > disponible:
        messages.error(
            request,
            f'El monto no puede superar {pesos(disponible)} '
            '(total del pedido menos las notas de crédito ya emitidas).'
        )
        return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)

    # Unidades devueltas por ítem (vuelven al stock del talle y color vendidos)
    devoluciones = []
    for item in pedido.items.select_related('variante__producto', 'variante__talle'):
        try:
            cantidad = int(request.POST.get(f'devolver_{item.id}') or 0)
        except (TypeError, ValueError):
            cantidad = 0
        if cantidad <= 0:
            continue
        maximo = unidades_devolvibles(item)
        if cantidad > maximo:
            messages.error(
                request,
                f'De {item.variante.producto.nombre} (talle {item.variante.talle.nombre}) '
                f'se pueden devolver como máximo {maximo} unidad(es).'
            )
            return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)
        devoluciones.append((item, cantidad))

    with transaction.atomic():
        nota = NotaCredito.objects.create(
            pedido=pedido,
            monto=monto_nota.quantize(Decimal('0.01')),
            motivo=motivo,
        )
        for item, cantidad in devoluciones:
            NotaCreditoItem.objects.create(nota_credito=nota, pedido_item=item, cantidad=cantidad)
            reponer_stock(item.variante, cantidad, item.color_nombre)

    detalle_stock = f' Se devolvieron {sum(c for _, c in devoluciones)} unidad(es) al stock.' if devoluciones else ''
    messages.success(request, f'Nota de crédito por {pesos(nota.monto)} creada correctamente.{detalle_stock}')
    return redirect('pedidos:detalle_pedido', pedido_id=pedido.id)


@admin_required
@require_POST
def actualizar_nota_credito(request, nota_id, accion):
    """Marca una nota de crédito vigente como usada (aplicada en otra compra) o la anula.
    Anularla vuelve a descontar las unidades que se habían devuelto al stock."""
    nota = get_object_or_404(NotaCredito, pk=nota_id)
    pedido_id = nota.pedido_id
    destino_redirect = (
        redirect('pedidos:detalle_pedido', pedido_id=pedido_id)
        if pedido_id
        else redirect('pedidos:ventas_presenciales')
    )

    if nota.estado != 'vigente':
        messages.error(request, 'Solo se pueden modificar notas de crédito vigentes.')
    elif accion == 'usada':
        nota.estado = 'usada'
        nota.fecha_uso = timezone.now()
        nota.save(update_fields=['estado', 'fecha_uso'])
        messages.success(request, f'Nota de crédito #{nota.id} marcada como usada.')
    elif accion == 'anular':
        try:
            with transaction.atomic():
                for devolucion in nota.items.select_related('pedido_item__variante__producto', 'pedido_item__variante__talle'):
                    descontar_stock(
                        devolucion.pedido_item.variante,
                        devolucion.cantidad,
                        devolucion.pedido_item.color_nombre,
                    )
                nota.estado = 'anulada'
                nota.save(update_fields=['estado'])
        except ValueError as error:
            messages.error(request, f'No se puede anular la nota de crédito: {error}')
        else:
            messages.success(request, f'Nota de crédito #{nota.id} anulada.')
    else:
        messages.error(request, 'Acción no válida.')

    return destino_redirect

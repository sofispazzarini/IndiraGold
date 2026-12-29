"""
Servicios de dominio para:
- Modificación controlada de ventas locales (VentaLocal) y pedidos web (Pedido).
- Recálculo de envío en pedidos web usando exclusivamente los mecanismos reales del proyecto
  (OpcionEnvioFlex / ConfiguracionEnvio para Flex; MiCorreo + ConfiguracionPaquete para Correo Argentino).
- Eliminación lógica exclusiva de ventas locales (VentaLocal) con restitución exacta de stock,
  conciliación separada de pagos e historial inmutable.

Reglas de concurrencia (MySQL InnoDB):
Orden global de adquisición de locks consistente con carritos/utils.py y pedidos/views.py:
  Cliente(pk) -> VentaLocal(pk) / Pedido(pk) -> Variante(pk ASC) -> VarianteColor(pk ASC) -> Producto(pk ASC).
"""
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
import re
from types import SimpleNamespace
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Sum
from django.utils import timezone

from carritos.utils import precio_unitario_vigente
from productos.models import Variante
from productos.stock import (
    aplicar_deltas_stock,
    resolver_variante_color_estricto,
    usa_stock_por_color,
    validar_stock,
)
from users.models import Cliente, Direccion

from .descuentos import calcular_totales
from .models import (
    Cambio,
    CambioLinea,
    ConfiguracionEnvio,
    EnvioPedido,
    HistorialModificacionVenta,
    NotaCredito,
    OpcionEnvioFlex,
    Pago,
    Pedido,
    PedidoItem,
    VentaLocal,
    VentaLocalItem,
)
from .servicios_envio import (
    ErrorEnvio,
    SERVICIOS_CORREO,
    calcular_paquete_envio,
    codigo_servicio_correo,
    cotizar_correo_argentino,
)
from .stock_pedidos import unidades_cambiadas, unidades_devolvibles

OPERACION_ID_RE = re.compile(r'^[0-9a-f]{32}$')

ESTADOS_PEDIDO_EDITABLES = (
    'pendiente',
    'aceptado',
    'en_preparacion',
    'listo_retirar',
    'preparando_envio',
)

ESTADOS_ENVIO_BLOQUEADOS = (
    'etiqueta_generada',
    'despachado',
    'en_transito',
    'entregado',
)

ESTADOS_CONCILIACION_ELIMINACION = (
    'pendiente_reintegro',
    'reintegrado',
    'acreditado',
)

ESTADOS_CONCILIACION_CON_OBSERVACION = (
    'reintegrado',
    'acreditado',
)

TOLERANCIA_COHERENCIA_HISTORICA = Decimal('0.02')


class ConflictoConcurrenciaError(ValueError):
    """La venta o pedido cambió entre la previsualización y la confirmación."""


def dinero(valor):
    return Decimal(str(valor or 0)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def validar_operacion_id(operacion_id):
    texto = str(operacion_id or '').strip()
    if not OPERACION_ID_RE.fullmatch(texto):
        raise ValueError('Revisá el resumen de cambios antes de confirmar la operación.')
    return texto


def validar_motivo(motivo, etiqueta='modificación', obligatorio=True):
    texto = str(motivo or '').strip()
    if obligatorio and not texto:
        raise ValueError(f'Indicá el motivo de la {etiqueta}.')
    return texto[:1000]


def normalizar_codigo_postal(codigo_postal):
    codigo_postal = (codigo_postal or '').strip()
    numeros = re.findall(r'\d+', codigo_postal)
    return numeros[0][:4] if numeros else codigo_postal


def resumen_economico(total_anterior, total_nuevo, monto_pagado):
    total_ant = dinero(total_anterior)
    total_nvo = dinero(total_nuevo)
    pagado = dinero(monto_pagado)
    diferencia = total_nvo - total_ant
    saldo_pendiente = max(total_nvo - pagado, Decimal('0.00'))
    saldo_a_favor = max(pagado - total_nvo, Decimal('0.00'))
    return {
        'total_anterior': total_ant,
        'total_nuevo': total_nvo,
        'diferencia_economica': diferencia,
        'monto_pagado': pagado,
        'saldo_pendiente': saldo_pendiente,
        'saldo_a_favor': saldo_a_favor,
    }


def serializar_resumen_economico(resumen):
    return {clave: str(valor) for clave, valor in resumen.items()}


def _leer_cantidad_positiva(valor):
    try:
        cantidad = int(str(valor).strip())
    except (TypeError, ValueError):
        return None
    return cantidad if cantidad >= 1 else None


def _resolver_color_canonico_item(variante, color_texto):
    """Devuelve el nombre canónico del color para persistir/agrupar, validando en modo estricto
    cuando la variante usa stock por color."""
    vc = resolver_variante_color_estricto(variante, color_texto)
    if vc is not None:
        return vc.color.nombre
    return (color_texto or '').strip()


def _validar_variante_agregable(variante):
    if not variante.activa:
        raise ValueError(
            f'El talle {variante.talle.nombre} de {variante.producto.nombre} está inactivo y no se puede agregar.'
        )
    if variante.producto.archivado or not variante.producto.activo:
        raise ValueError(
            f'El producto {variante.producto.nombre} está archivado o inactivo y no se puede agregar.'
        )


def _color_item_venta_canonico(item):
    texto = (item.color or '').strip()
    if texto.startswith('#'):
        encontrados = list(item.variante.colores.filter(codigo_hex__iexact=texto)[:2])
        if len(encontrados) == 1:
            return encontrados[0].nombre
    return texto


def _unidades_cambiadas_venta_local(venta):
    """Mapa {(variante_id, color_lower): cantidad_devuelta} de cambios registrados en la venta local."""
    mapa = {}
    for cambio in venta.cambios.prefetch_related('lineas').all():
        lineas = list(cambio.lineas.all())
        if lineas:
            for linea in lineas:
                if linea.lado != 'devuelto' or not linea.variante_id:
                    continue
                clave = (linea.variante_id, (linea.color or '').strip().casefold())
                mapa[clave] = mapa.get(clave, 0) + linea.cantidad
        elif cambio.variante_devuelta_id:
            clave = (cambio.variante_devuelta_id, (cambio.color_devuelto or '').strip().casefold())
            mapa[clave] = mapa.get(clave, 0) + (cambio.cantidad_devuelta or 1)
    return mapa


def _ajuste_cambios_positivos_venta_local(venta):
    return sum(
        (dinero(c.diferencia) for c in venta.cambios.all() if c.diferencia and c.diferencia > 0),
        Decimal('0.00'),
    )


def _snapshot_venta_local(venta):
    items = list(
        venta.items.select_related('producto', 'variante__talle').order_by('id')
    )
    pagos = list(venta.pagos.order_by('fecha', 'id'))
    return {
        'venta_id': venta.pk,
        'cliente_id': venta.cliente_id,
        'total': str(dinero(venta.total)),
        'monto_pagado': str(dinero(venta.monto_pagado)),
        'saldo_pendiente': str(dinero(venta.saldo_pendiente)),
        'saldo_a_favor': str(dinero(venta.saldo_a_favor)),
        'estado_pago': venta.estado_pago,
        'metodo_pago': venta.metodo_pago,
        'descuento_pago_porcentaje': str(dinero(venta.descuento_pago_porcentaje)),
        'descuento_pago_monto': str(dinero(venta.descuento_pago_monto)),
        'metodo_entrega': venta.metodo_entrega,
        'costo_envio': str(dinero(venta.costo_envio)),
        'opcion_flex_id': venta.opcion_flex_id,
        'direccion_id': venta.direccion_id,
        'direccion_envio': venta.direccion_efectiva,
        'retencion': str(dinero(venta.retencion)),
        'eliminada': bool(venta.eliminada),
        'stock_descontado': bool(venta.stock_descontado),
        'items': [
            {
                'item_id': it.id,
                'producto_id': it.producto_id,
                'producto': it.producto.nombre,
                'variante_id': it.variante_id,
                'talle': it.variante.talle.nombre,
                'color': it.color or '',
                'cantidad': it.cantidad,
                'precio_unitario': str(dinero(it.precio_unitario)),
                'subtotal': str(dinero(it.subtotal)),
            }
            for it in items
        ],
        'pagos': [
            {
                'pago_id': p.id,
                'monto': str(dinero(p.monto)),
                'metodo_pago': p.metodo_pago or '',
                'fecha': timezone.localtime(p.fecha).isoformat() if p.fecha else '',
                'retencion': str(dinero(p.retencion)) if p.retencion is not None else None,
                'estado_conciliacion': p.estado_conciliacion,
                'observacion_conciliacion': p.observacion_conciliacion or '',
            }
            for p in pagos
        ],
    }


def estado_hash_venta_local(venta):
    payload = _snapshot_venta_local(venta)
    payload['cambios_ids'] = list(venta.cambios.order_by('id').values_list('id', flat=True))
    payload['notas_credito'] = list(
        venta.notas_credito.order_by('id').values_list('id', 'estado', 'monto')
    )
    serializado = json.dumps(payload, sort_keys=True, default=str)
    return sha256(serializado.encode('utf-8')).hexdigest()


# =============================================================================
# A. MODIFICACIÓN DE VENTAS LOCALES (VentaLocal)
# =============================================================================

def _validar_y_preparar_lineas_venta_local(venta, items_input):
    if not isinstance(items_input, list) or not items_input:
        raise ValueError('La venta debe tener al menos un producto. Para vaciarla completamente, usá Eliminar venta.')

    existentes_por_id = {
        it.id: it
        for it in venta.items.select_related('producto', 'variante__producto', 'variante__talle')
    }
    lineas_normalizadas = []
    cambios_detalle = []
    ids_conservados = set()

    for entrada in items_input:
        if not isinstance(entrada, dict):
            raise ValueError('Formato de ítems inválido.')
        cantidad = _leer_cantidad_positiva(entrada.get('cantidad'))
        if not cantidad:
            raise ValueError('Todas las cantidades deben ser números enteros mayores a cero.')

        item_id_raw = entrada.get('item_id')
        item_existente = None
        if item_id_raw is not None and str(item_id_raw).strip() != '':
            if not str(item_id_raw).strip().isdigit():
                raise ValueError('Referencia de ítem inválida.')
            item_existente = existentes_por_id.get(int(str(item_id_raw).strip()))
            if not item_existente:
                raise ValueError('Uno de los ítems indicados no pertenece a esta venta.')
            if item_existente.id in ids_conservados:
                raise ValueError('Hay ítems duplicados en la solicitud de modificación.')
            ids_conservados.add(item_existente.id)

        variante_id_raw = str(entrada.get('variante_id') or '').strip()
        if not variante_id_raw.isdigit():
            raise ValueError('Seleccioná un producto y talle válido.')
        variante = (
            Variante.objects.select_related('producto', 'talle')
            .filter(pk=int(variante_id_raw))
            .first()
        )
        if not variante:
            raise ValueError('La variante seleccionada no existe.')

        color_input = (entrada.get('color') or '').strip()
        cambio_variante = item_existente is None or item_existente.variante_id != variante.id

        if cambio_variante:
            _validar_variante_agregable(variante)
            color_canonico = _resolver_color_canonico_item(variante, color_input)
            precio_unitario = dinero(precio_unitario_vigente(variante))
        else:
            # Misma variante: conserva siempre el precio histórico (no hay edición manual de precio)
            if color_input.casefold() != _color_item_venta_canonico(item_existente).casefold():
                color_canonico = _resolver_color_canonico_item(variante, color_input)
            else:
                color_canonico = _resolver_color_canonico_item(variante, item_existente.color)
            precio_unitario = dinero(item_existente.precio_unitario)

        subtotal = dinero(precio_unitario * cantidad)
        lineas_normalizadas.append({
            'item_existente': item_existente,
            'variante': variante,
            'producto': variante.producto,
            'color': color_canonico,
            'cantidad': cantidad,
            'precio_unitario': precio_unitario,
            'subtotal': subtotal,
        })

        if item_existente is None:
            cambios_detalle.append({
                'tipo': 'agregado',
                'descripcion': f'{variante.producto.nombre} · Talle {variante.talle.nombre}' + (f' · {color_canonico}' if color_canonico else ''),
                'cantidad_anterior': 0,
                'cantidad_nueva': cantidad,
                'precio_anterior': None,
                'precio_nuevo': str(precio_unitario),
            })
        else:
            color_ant = _color_item_venta_canonico(item_existente)
            if (
                item_existente.variante_id != variante.id
                or color_ant.casefold() != color_canonico.casefold()
                or item_existente.cantidad != cantidad
            ):
                cambios_detalle.append({
                    'tipo': 'modificado',
                    'descripcion_anterior': (
                        f'{item_existente.producto.nombre} · Talle {item_existente.variante.talle.nombre}'
                        + (f' · {color_ant}' if color_ant else '')
                    ),
                    'descripcion_nueva': (
                        f'{variante.producto.nombre} · Talle {variante.talle.nombre}'
                        + (f' · {color_canonico}' if color_canonico else '')
                    ),
                    'cantidad_anterior': item_existente.cantidad,
                    'cantidad_nueva': cantidad,
                    'precio_anterior': str(dinero(item_existente.precio_unitario)),
                    'precio_nuevo': str(precio_unitario),
                })

    for item_id, item_ant in existentes_por_id.items():
        if item_id not in ids_conservados:
            color_ant = _color_item_venta_canonico(item_ant)
            cambios_detalle.append({
                'tipo': 'eliminado',
                'descripcion': (
                    f'{item_ant.producto.nombre} · Talle {item_ant.variante.talle.nombre}'
                    + (f' · {color_ant}' if color_ant else '')
                ),
                'cantidad_anterior': item_ant.cantidad,
                'cantidad_nueva': 0,
                'precio_anterior': str(dinero(item_ant.precio_unitario)),
                'precio_nuevo': None,
            })

    # Respetar prendas ya involucradas en Cambio / CambioLinea de esta venta local
    cambiadas_por_clave = _unidades_cambiadas_venta_local(venta)
    if cambiadas_por_clave:
        propuestas_por_clave = {}
        for linea in lineas_normalizadas:
            clave = (linea['variante'].id, linea['color'].casefold())
            propuestas_por_clave[clave] = propuestas_por_clave.get(clave, 0) + linea['cantidad']
        for clave, min_cambiadas in cambiadas_por_clave.items():
            if propuestas_por_clave.get(clave, 0) < min_cambiadas:
                raise ValueError(
                    'No podés quitar ni reducir un producto por debajo de las unidades '
                    f'que ya fueron cambiadas en esta venta (mínimo requerido: {min_cambiadas}).'
                )

    return lineas_normalizadas, cambios_detalle


def _deltas_stock_venta_local(venta, lineas_propuestas):
    """Calcula deltas netos de stock: (variante, delta, color) donde +N descuenta y -N restituye."""
    deltas = []
    for item_ant in venta.items.select_related('variante__producto', 'variante__talle'):
        # Verificación estricta de que el stock saliente/entrante del ítem existente es resoluble
        color_ant = _resolver_color_canonico_item(item_ant.variante, item_ant.color)
        deltas.append((item_ant.variante, -item_ant.cantidad, color_ant))
    for linea in lineas_propuestas:
        deltas.append((linea['variante'], linea['cantidad'], linea['color']))
    return _consolidar_deltas_preview(deltas)


def _consolidar_deltas_preview(deltas):
    """Consolida deltas en memoria para vista previa y devuelve (lista_tuplas, lista_resumen)."""
    agrupado = {}
    for variante, delta, color in deltas:
        if not delta:
            continue
        vc = resolver_variante_color_estricto(variante, color)
        color_canon = vc.color.nombre if vc else (color or '').strip()
        clave = (variante.pk, vc.pk if vc else None)
        if clave not in agrupado:
            agrupado[clave] = {
                'variante': variante,
                'variante_color': vc,
                'color': color_canon,
                'delta': 0,
            }
        agrupado[clave]['delta'] += int(delta)

    tuplas = []
    resumen = []
    for dato in agrupado.values():
        if dato['delta'] == 0:
            continue
        v = dato['variante']
        vc = dato['variante_color']
        d = dato['delta']
        if d > 0:
            disponible = vc.stock if vc else v.stock
            if d > disponible:
                detalle_color = f' color {vc.color.nombre}' if vc else ''
                raise ValueError(
                    f'No hay stock suficiente para {v.producto.nombre} '
                    f'(talle {v.talle.nombre}{detalle_color}). '
                    f'Disponible: {disponible}, necesario: {d}'
                )
        tuplas.append((v, d, dato['color']))
        resumen.append({
            'variante_id': v.pk,
            'producto': v.producto.nombre,
            'talle': v.talle.nombre,
            'color': dato['color'],
            'delta': d,
            'accion': 'descuento' if d > 0 else 'restitucion',
            'cantidad': abs(d),
        })
    return tuplas, resumen


def _formatear_direccion_dict(datos):
    if not datos or not any(
        (datos.get(c) or '').strip()
        for c in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia')
    ):
        return ''
    partes = [
        (datos.get(c) or '').strip()
        for c in ('calle_numero', 'localidad', 'provincia')
        if (datos.get(c) or '').strip()
    ]
    texto = ', '.join(partes)
    cp = (datos.get('codigo_postal') or '').strip()
    ref = (datos.get('direccion_referencia') or '').strip()
    if cp:
        texto = f'{texto} - CP {cp}' if texto else f'CP {cp}'
    if ref:
        texto = f'{texto} (Ref: {ref})' if texto else f'Ref: {ref}'
    return texto


def _preparar_direccion_venta_local(venta, datos):
    """Valida una modificación opcional de la modalidad de entrega (local <-> envio) y dirección
    de VentaLocal.
    - Permite pasar de Retiro en local ('local') a Con envío ('envio') y viceversa.
    - Si pasa a 'envio' o cambia dirección/opción, recalcula el costo usando OpcionEnvioFlex /
      ConfiguracionEnvio (nunca inventa costos).
    - Si pasa a 'local', el costo de envío pasa a $0,00.
    - Nunca modifica registros en users.Direccion."""
    actual = venta.direccion_efectiva
    metodo_anterior = venta.metodo_entrega
    metodo_nuevo = str(datos.get('metodo_entrega') or metodo_anterior).strip()
    if metodo_nuevo not in ('local', 'envio'):
        raise ValueError('Método de entrega inválido. Elegí "Retiro en local" o "Con envío".')

    cambio_metodo = metodo_nuevo != metodo_anterior
    costo_original = dinero(venta.costo_envio if metodo_anterior == 'envio' else Decimal('0.00'))
    direccion_input = datos.get('direccion')

    # Caso 1: queda o pasa a Retiro en local
    if metodo_nuevo == 'local':
        if not cambio_metodo and isinstance(direccion_input, dict) and (
            str(direccion_input.get('direccion_id') or '').strip()
            or str(direccion_input.get('opcion_flex_id') or '').strip()
            or any(
                str(direccion_input.get(c) or '').strip()
                for c in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia')
            )
        ):
            raise ValueError('Para asignar una dirección, cambiá la entrega a "Con envío".')

        vacia = {
            'calle_numero': '',
            'localidad': '',
            'provincia': '',
            'codigo_postal': '',
            'direccion_referencia': '',
            'es_propia': False,
        }
        diferencia_envio = Decimal('0.00') - costo_original
        return {
            'aplica_direccion': False,
            'metodo_entrega_anterior': metodo_anterior,
            'metodo_entrega_nuevo': 'local',
            'cambio_metodo': cambio_metodo,
            'direccion_modificada': cambio_metodo,
            'envio_modificado': cambio_metodo or diferencia_envio != Decimal('0.00'),
            'direccion_obj': None if cambio_metodo else venta.direccion,
            'opcion_flex': None,
            'costo_envio_original': costo_original,
            'costo_envio_nuevo': Decimal('0.00'),
            'diferencia_envio': diferencia_envio,
            'detalle_envio': 'Retiro en local',
            'direccion_anterior': actual,
            'direccion_nueva': vacia if cambio_metodo else actual,
            'texto_anterior': _formatear_direccion_dict(actual) if metodo_anterior == 'envio' else 'Retiro en local',
            'texto_nuevo': 'Retiro en local',
        }

    # Caso 2: queda o pasa a Con envío ('envio')
    if not isinstance(direccion_input, dict):
        if cambio_metodo:
            raise ValueError('Seleccioná una dirección de envío para pasar la venta a "Con envío".')
        return {
            'aplica_direccion': True,
            'metodo_entrega_anterior': metodo_anterior,
            'metodo_entrega_nuevo': 'envio',
            'cambio_metodo': False,
            'direccion_modificada': False,
            'envio_modificado': False,
            'direccion_obj': venta.direccion,
            'opcion_flex': venta.opcion_flex,
            'costo_envio_original': costo_original,
            'costo_envio_nuevo': costo_original,
            'diferencia_envio': Decimal('0.00'),
            'detalle_envio': venta.opcion_flex.nombre if venta.opcion_flex else 'Envío',
            'direccion_anterior': actual,
            'direccion_nueva': actual,
            'texto_anterior': _formatear_direccion_dict(actual),
            'texto_nuevo': _formatear_direccion_dict(actual),
        }

    direccion_id_raw = direccion_input.get('direccion_id')
    direccion_obj = venta.direccion
    cambio_fk = False
    if direccion_id_raw is not None and str(direccion_id_raw).strip() != '':
        if not str(direccion_id_raw).strip().isdigit():
            raise ValueError('La dirección seleccionada no es válida.')
        direccion_obj = Direccion.objects.filter(
            pk=int(str(direccion_id_raw).strip()),
            cliente_id=venta.cliente_id,
        ).first()
        if not direccion_obj:
            raise ValueError('La dirección seleccionada no pertenece a la clienta de esta venta.')
        cambio_fk = direccion_obj.pk != venta.direccion_id
        nueva = {
            'calle_numero': f'{direccion_obj.calle} {direccion_obj.numero}'.strip()[:255],
            'localidad': (direccion_obj.ciudad or '').strip()[:100],
            'provincia': (direccion_obj.provincia or '').strip()[:50],
            'codigo_postal': (direccion_obj.codigo_postal or '').strip()[:10],
            'direccion_referencia': (direccion_obj.referencia or '').strip()[:255],
            'es_propia': True,
        }
    else:
        nueva = {
            'calle_numero': str(direccion_input.get('calle_numero') if 'calle_numero' in direccion_input else actual['calle_numero'] or '').strip()[:255],
            'localidad': str(direccion_input.get('localidad') if 'localidad' in direccion_input else actual['localidad'] or '').strip()[:100],
            'provincia': str(direccion_input.get('provincia') if 'provincia' in direccion_input else actual['provincia'] or '').strip()[:50],
            'codigo_postal': str(direccion_input.get('codigo_postal') if 'codigo_postal' in direccion_input else actual['codigo_postal'] or '').strip()[:10],
            'direccion_referencia': str(direccion_input.get('direccion_referencia') if 'direccion_referencia' in direccion_input else actual['direccion_referencia'] or '').strip()[:255],
            'es_propia': True,
        }

    opcion_flex_id_raw = direccion_input.get('opcion_flex_id')
    if opcion_flex_id_raw is not None and str(opcion_flex_id_raw).strip() != '':
        if not str(opcion_flex_id_raw).strip().isdigit():
            raise ValueError('La opción de envío seleccionada no es válida.')
        opcion_flex_id_solicitada = int(str(opcion_flex_id_raw).strip())
    else:
        opcion_flex_id_solicitada = None

    cambio_opcion_flex = (
        opcion_flex_id_solicitada is not None
        and opcion_flex_id_solicitada != venta.opcion_flex_id
    )

    modificada = cambio_metodo or cambio_fk or any(
        nueva[c] != (actual.get(c) or '')
        for c in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia')
    )
    if modificada and not nueva['calle_numero']:
        raise ValueError('Indicá la calle y altura para la dirección de envío de la venta.')
    if modificada and not nueva['localidad']:
        raise ValueError('Indicá la localidad para la dirección de envío de la venta.')

    # Recalcular costo de envío cuando cambia la modalidad, la dirección o la opción Flex
    opcion_flex_nueva = venta.opcion_flex
    costo_nuevo = costo_original
    detalle_envio = venta.opcion_flex.nombre if venta.opcion_flex else 'Envío'

    if modificada or cambio_opcion_flex:
        direccion_eval = SimpleNamespace(
            calle=nueva['calle_numero'],
            numero='',
            ciudad=nueva['localidad'],
            provincia=nueva['provincia'],
            codigo_postal=nueva['codigo_postal'],
        )
        opciones_activas = list(OpcionEnvioFlex.objects.filter(activo=True))
        if opciones_activas:
            if opcion_flex_id_solicitada is not None:
                opcion_flex_nueva = next(
                    (op for op in opciones_activas if op.id == opcion_flex_id_solicitada), None
                )
                if not opcion_flex_nueva:
                    raise ValueError('La opción de envío seleccionada no está activa.')
                if not opcion_flex_nueva.incluye_direccion(direccion_eval):
                    raise ValueError(
                        f'La dirección seleccionada no está dentro de las zonas de {opcion_flex_nueva.nombre}.'
                    )
            else:
                if (
                    not cambio_metodo
                    and venta.opcion_flex_id
                    and any(op.id == venta.opcion_flex_id for op in opciones_activas)
                    and venta.opcion_flex.incluye_direccion(direccion_eval)
                ):
                    opcion_flex_nueva = next(op for op in opciones_activas if op.id == venta.opcion_flex_id)
                else:
                    compatibles = [op for op in opciones_activas if op.incluye_direccion(direccion_eval)]
                    if not compatibles:
                        raise ValueError(
                            'La nueva dirección no está dentro de ninguna zona de envío habilitada; '
                            'no se puede calcular el costo de envío.'
                        )
                    opcion_flex_nueva = compatibles[0]
            costo_nuevo = dinero(opcion_flex_nueva.costo_actual)
            detalle_envio = opcion_flex_nueva.nombre
        else:
            config_envio = ConfiguracionEnvio.actual()
            if config_envio.flex_activo and config_envio.zonas_flex_lista:
                if not _direccion_en_zona_flex_legacy(direccion_eval, config_envio.zonas_flex_lista):
                    raise ValueError('La nueva dirección está fuera de las zonas habilitadas de Envío Flex.')
                costo_nuevo = dinero(config_envio.costo_flex)
                detalle_envio = 'Envío Flex'

    diferencia_envio = costo_nuevo - costo_original
    envio_modificado = cambio_metodo or modificada or cambio_opcion_flex or diferencia_envio != Decimal('0.00')

    return {
        'aplica_direccion': True,
        'metodo_entrega_anterior': metodo_anterior,
        'metodo_entrega_nuevo': 'envio',
        'cambio_metodo': cambio_metodo,
        'direccion_modificada': modificada,
        'envio_modificado': envio_modificado,
        'direccion_obj': direccion_obj,
        'opcion_flex': opcion_flex_nueva,
        'costo_envio_original': costo_original,
        'costo_envio_nuevo': costo_nuevo,
        'diferencia_envio': diferencia_envio,
        'detalle_envio': detalle_envio,
        'direccion_anterior': actual,
        'direccion_nueva': nueva if modificada else actual,
        'texto_anterior': _formatear_direccion_dict(actual) if metodo_anterior == 'envio' else 'Retiro en local',
        'texto_nuevo': _formatear_direccion_dict(nueva if modificada else actual),
    }


def preparar_modificacion_venta_local(venta, datos):
    """Valida una modificación propuesta sobre VentaLocal sin guardar nada.
    Admite modificar ítems, modificar la dirección/envío (recalculando costo si cambia), o ambos."""
    if venta.eliminada:
        raise ValueError('Esta venta local fue eliminada y no puede modificarse.')

    direccion_plan = _preparar_direccion_venta_local(venta, datos)

    items_input = datos.get('items')
    if items_input is None:
        lineas_propuestas = None
        cambios_detalle = []
    else:
        lineas_propuestas, cambios_detalle = _validar_y_preparar_lineas_venta_local(venta, items_input)

    if not cambios_detalle and not direccion_plan['envio_modificado']:
        raise ValueError('No realizaste ningún cambio en los productos ni en la dirección/envío de la venta.')

    deltas_tuplas = []
    movimientos_previstos = []
    costo_envio_nuevo = direccion_plan['costo_envio_nuevo']
    porcentaje_pago_hist = dinero(venta.descuento_pago_porcentaje)
    cambio_importe_envio = direccion_plan['diferencia_envio'] != Decimal('0.00')

    if cambios_detalle:
        if venta.stock_descontado:
            deltas_tuplas, movimientos_previstos = _deltas_stock_venta_local(venta, lineas_propuestas)
        else:
            for linea in lineas_propuestas:
                if linea['item_existente'] is None:
                    validar_stock(linea['variante'], linea['cantidad'], linea['color'] or None)
        subtotal_nuevo = sum((linea['subtotal'] for linea in lineas_propuestas), Decimal('0.00'))
    else:
        subtotal_nuevo = sum((dinero(it.subtotal) for it in venta.items.all()), Decimal('0.00'))

    ajuste_cambios = _ajuste_cambios_positivos_venta_local(venta)
    if cambios_detalle or cambio_importe_envio:
        totales = calcular_totales(subtotal_nuevo, costo_envio_nuevo, porcentaje_pago_hist)
        total_nuevo = dinero(totales['total'] + ajuste_cambios)
        descuento_pago_monto_nuevo = dinero(totales['descuento'])

        # No bajar total por debajo de notas de crédito activas/usadas emitidas sobre esta venta
        nc_emitidas = (
            venta.notas_credito.filter(estado__in=('vigente', 'usada')).aggregate(total=Sum('monto'))['total']
            or Decimal('0.00')
        )
        if total_nuevo < nc_emitidas:
            raise ValueError(
                f'El nuevo total (${total_nuevo}) no puede ser menor a las notas de crédito '
                f'vigentes o usadas emitidas sobre esta venta (${dinero(nc_emitidas)}).'
            )
    else:
        # Cambio de dirección con mismo costo de envío: total, descuentos y saldos sin cambios
        total_nuevo = dinero(venta.total)
        descuento_pago_monto_nuevo = dinero(venta.descuento_pago_monto)

    eco = resumen_economico(venta.total, total_nuevo, venta.monto_pagado)
    return {
        'lineas': lineas_propuestas,
        'cambios_detalle': cambios_detalle,
        'direccion_plan': direccion_plan,
        'deltas_tuplas': deltas_tuplas,
        'movimientos_previstos': movimientos_previstos,
        'subtotal_nuevo': subtotal_nuevo,
        'costo_envio_nuevo': costo_envio_nuevo,
        'descuento_pago_porcentaje': porcentaje_pago_hist,
        'descuento_pago_monto': descuento_pago_monto_nuevo,
        'ajuste_cambios': ajuste_cambios,
        'total_nuevo': total_nuevo,
        'economico': eco,
        'estado_hash': estado_hash_venta_local(venta),
    }


def confirmar_modificacion_venta_local(venta_id, datos, usuario):
    """Aplica la modificación de VentaLocal en una única transacción atómica e idempotente."""
    operacion_id = validar_operacion_id(datos.get('operacion_id'))
    motivo = validar_motivo(datos.get('motivo'), 'modificación', obligatorio=False)
    estado_hash_esperado = str(datos.get('estado_hash') or '').strip()

    try:
        with transaction.atomic():
            # Verificar idempotencia antes de tocar nada
            existente = HistorialModificacionVenta.objects.filter(operacion_id=operacion_id).first()
            if existente:
                if existente.venta_local_id != venta_id or existente.tipo_operacion != 'modificacion_venta_local':
                    raise ValueError('Identificador de operación inválido.')
                return {
                    'duplicado': True,
                    'historial_id': existente.pk,
                    'venta_id': venta_id,
                }

            # Obtener cliente_id sin bloquear todavía para adquirir locks en orden global:
            # Cliente(pk) -> VentaLocal(pk) -> Variante -> VarianteColor -> Producto
            venta_ref = VentaLocal.all_objects.filter(pk=venta_id).values('pk', 'cliente_id').first()
            if not venta_ref:
                raise ValueError('La venta local no existe.')

            cliente = Cliente.objects.select_for_update().get(pk=venta_ref['cliente_id'])
            venta = VentaLocal.all_objects.select_for_update().get(pk=venta_id)

            if estado_hash_esperado and estado_hash_venta_local(venta) != estado_hash_esperado:
                raise ConflictoConcurrenciaError(
                    'La venta cambió mientras revisabas el resumen. Volvé a previsualizar antes de confirmar.'
                )

            plan = preparar_modificacion_venta_local(venta, datos)
            snapshot_anterior = _snapshot_venta_local(venta)
            total_anterior = dinero(venta.total)
            costo_envio_anterior = dinero(venta.costo_envio)
            saldo_anterior = dinero(venta.saldo_pendiente)

            movimientos_aplicados = []
            if plan['cambios_detalle']:
                if venta.stock_descontado and plan['deltas_tuplas']:
                    movimientos_aplicados = aplicar_deltas_stock(plan['deltas_tuplas'], estricto=True)

                # Actualizar ítems en BD (sin duplicados y conservando referencias válidas)
                ids_actualizados = []
                for linea in plan['lineas']:
                    item_ex = linea['item_existente']
                    if item_ex is not None:
                        item_ex.producto = linea['producto']
                        item_ex.variante = linea['variante']
                        item_ex.color = linea['color']
                        item_ex.cantidad = linea['cantidad']
                        item_ex.precio_unitario = linea['precio_unitario']
                        item_ex.subtotal = linea['subtotal']
                        item_ex.save(update_fields=[
                            'producto', 'variante', 'color', 'cantidad', 'precio_unitario', 'subtotal'
                        ])
                        ids_actualizados.append(item_ex.pk)
                    else:
                        nuevo = VentaLocalItem.objects.create(
                            venta=venta,
                            producto=linea['producto'],
                            variante=linea['variante'],
                            color=linea['color'],
                            cantidad=linea['cantidad'],
                            precio_unitario=linea['precio_unitario'],
                            subtotal=linea['subtotal'],
                        )
                        ids_actualizados.append(nuevo.pk)

                venta.items.exclude(pk__in=ids_actualizados).delete()

            # Actualizar modalidad de entrega, dirección propia y opción/costo de envío en VentaLocal
            # (NUNCA mutar users.Direccion)
            campos_venta = []
            dir_plan = plan['direccion_plan']
            if dir_plan['cambio_metodo']:
                venta.metodo_entrega = dir_plan['metodo_entrega_nuevo']
                campos_venta.append('metodo_entrega')

            if dir_plan['direccion_modificada']:
                dir_nueva = dir_plan['direccion_nueva']
                venta.calle_numero = dir_nueva['calle_numero'] or None
                venta.localidad = dir_nueva['localidad'] or None
                venta.provincia = dir_nueva['provincia'] or None
                venta.codigo_postal = dir_nueva['codigo_postal'] or None
                venta.direccion_referencia = dir_nueva['direccion_referencia'] or None
                campos_venta.extend([
                    'calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia'
                ])
                if dir_plan['direccion_obj'] != venta.direccion:
                    venta.direccion = dir_plan['direccion_obj']
                    campos_venta.append('direccion')

            if dir_plan['envio_modificado']:
                if dir_plan['opcion_flex'] != venta.opcion_flex:
                    venta.opcion_flex = dir_plan['opcion_flex']
                    campos_venta.append('opcion_flex')
                if dir_plan['diferencia_envio'] != Decimal('0.00') or dir_plan['cambio_metodo']:
                    venta.costo_envio = dir_plan['costo_envio_nuevo']
                    campos_venta.append('costo_envio')

            eco = plan['economico']
            recalculo_importes = bool(plan['cambios_detalle']) or dir_plan['diferencia_envio'] != Decimal('0.00')
            if recalculo_importes:
                venta.total = eco['total_nuevo']
                venta.descuento_pago_monto = plan['descuento_pago_monto']
                venta.saldo_pendiente = eco['saldo_pendiente']
                venta.estado_pago = 'PARCIAL' if eco['saldo_pendiente'] > 0 else 'PAGADO'
                campos_venta.extend(['total', 'descuento_pago_monto', 'saldo_pendiente', 'estado_pago'])

            # NUNCA tocar venta.monto_pagado, venta.retencion, PagoVentaLocal ni users.Direccion
            if campos_venta:
                venta.save(update_fields=list(dict.fromkeys(campos_venta)))

            # Ajustar deuda_total del cliente si cambió saldo_pendiente (por ítems o por diferencia de envío)
            if recalculo_importes:
                delta_deuda = eco['saldo_pendiente'] - saldo_anterior
                if delta_deuda != 0:
                    cliente.deuda_total = max(Decimal('0.00'), dinero(cliente.deuda_total) + delta_deuda)
                    cliente.save(update_fields=['deuda_total'])

            snapshot_nuevo = _snapshot_venta_local(venta)
            historial = HistorialModificacionVenta.objects.create(
                tipo_operacion='modificacion_venta_local',
                venta_local=venta,
                operacion_id=operacion_id,
                usuario=usuario,
                motivo=motivo,
                total_anterior=total_anterior,
                total_nuevo=eco['total_nuevo'],
                diferencia_economica=eco['diferencia_economica'],
                costo_envio_anterior=costo_envio_anterior,
                costo_envio_nuevo=plan['costo_envio_nuevo'],
                monto_pagado_al_momento=eco['monto_pagado'],
                saldo_pendiente_nuevo=eco['saldo_pendiente'],
                saldo_a_favor_nuevo=eco['saldo_a_favor'],
                datos_anteriores=snapshot_anterior,
                datos_nuevos=snapshot_nuevo,
                movimientos_stock=movimientos_aplicados,
            )

            return {
                'duplicado': False,
                'historial_id': historial.pk,
                'venta_id': venta.pk,
                'economico': serializar_resumen_economico(eco),
                'movimientos_stock': movimientos_aplicados,
            }
    except IntegrityError:
        existente = HistorialModificacionVenta.objects.filter(
            operacion_id=operacion_id,
            venta_local_id=venta_id,
            tipo_operacion='modificacion_venta_local',
        ).first()
        if existente:
            return {
                'duplicado': True,
                'historial_id': existente.pk,
                'venta_id': venta_id,
            }
        raise


# =============================================================================
# B. ELIMINACIÓN EXCLUSIVA DE VENTAS LOCALES (VentaLocal)
# =============================================================================

def preparar_eliminacion_venta_local(venta, datos=None):
    """Evalúa si la VentaLocal puede eliminarse con restitución exacta de stock (fail-closed).
    Devuelve el plan exacto de restitución, deuda a descontar y pagos a conciliar."""
    datos = datos or {}
    if venta.eliminada or venta.stock_restituido:
        raise ValueError('Esta venta local ya fue eliminada anteriormente.')

    # Regla confirmada #3: bloquear eliminación si tiene Cambio o CambioLinea
    if venta.cambios.exists() or CambioLinea.objects.filter(cambio__venta_local_id=venta.pk).exists():
        raise ValueError(
            'No se puede eliminar esta venta local porque tiene cambios de prendas registrados. '
            'Se bloquea para evitar restituir stock incorrecto.'
        )

    # Notas de crédito activas o usadas bloquean eliminación
    if venta.notas_credito.filter(estado='usada').exists():
        raise ValueError(
            'No se puede eliminar esta venta local porque originó una nota de crédito que ya fue usada.'
        )
    if venta.notas_credito.filter(estado='vigente').exists():
        raise ValueError(
            'Esta venta local tiene una nota de crédito vigente. Anulala primero antes de eliminar la venta.'
        )

    if not venta.stock_descontado:
        raise ValueError(
            'No hay constancia de que esta venta local haya descontado stock originalmente; '
            'no se puede realizar una restitución automática.'
        )

    items = list(venta.items.select_related('producto', 'variante__producto', 'variante__talle').order_by('id'))
    if not items:
        raise ValueError(
            'Esta venta histórica no tiene ítems registrados; no se puede determinar qué mercadería restituir.'
        )

    # Validación de coherencia histórica (detecta ventas pre-0035 con ítems perdidos por CASCADE)
    subtotal_items = Decimal('0.00')
    deltas_brutos = []
    for item in items:
        if item.cantidad <= 0:
            raise ValueError('La venta contiene un ítem con cantidad inválida; no se puede restituir stock.')
        subtotal_items += dinero(item.subtotal)
        color_canon = _resolver_color_canonico_item(item.variante, item.color)
        deltas_brutos.append((item.variante, -item.cantidad, color_canon))

    costo_envio = dinero(venta.costo_envio if venta.metodo_entrega == 'envio' else Decimal('0.00'))
    total_esperado = calcular_totales(
        subtotal_items, costo_envio, dinero(venta.descuento_pago_porcentaje)
    )['total']
    if abs(dinero(venta.total) - dinero(total_esperado)) > TOLERANCIA_COHERENCIA_HISTORICA:
        raise ValueError(
            'Los ítems registrados no coinciden con el total histórico de la venta; '
            'no hay información suficiente para restituir stock de forma segura.'
        )

    deltas_tuplas, movimientos_previstos = _consolidar_deltas_preview(deltas_brutos)

    pagos = list(venta.pagos.order_by('fecha', 'id'))
    tiene_pagos = bool(pagos) or dinero(venta.monto_pagado) > Decimal('0.00')

    estado_conciliacion = (datos.get('estado_conciliacion') or '').strip()
    observacion_conciliacion = (datos.get('observacion_conciliacion') or '').strip()[:1000]

    if tiene_pagos and datos.get('validar_conciliacion'):
        if estado_conciliacion not in ESTADOS_CONCILIACION_ELIMINACION:
            raise ValueError(
                'Indicá qué ocurrió con el dinero cobrado '
                '(Pendiente de reintegro, Reintegrado manualmente o Resuelto con crédito).'
            )
        if estado_conciliacion in ESTADOS_CONCILIACION_CON_OBSERVACION and not observacion_conciliacion:
            raise ValueError(
                'Para "Reintegrado manualmente" o "Resuelto con crédito" es obligatorio '
                'cargar una observación dejando constancia de lo ocurrido.'
            )

    return {
        'venta_id': venta.pk,
        'deltas_tuplas': deltas_tuplas,
        'movimientos_previstos': movimientos_previstos,
        'saldo_pendiente_a_descontar': dinero(venta.saldo_pendiente),
        'monto_pagado': dinero(venta.monto_pagado),
        'tiene_pagos': tiene_pagos,
        'pagos': [
            {
                'id': p.id,
                'fecha': timezone.localtime(p.fecha).strftime('%d/%m/%Y %H:%M'),
                'metodo_pago': p.get_metodo_pago_display() or 'No especificado',
                'monto': str(dinero(p.monto)),
                'retencion': str(dinero(p.retencion)) if p.retencion is not None else None,
            }
            for p in pagos
        ],
        'estado_conciliacion': estado_conciliacion if tiene_pagos else 'vigente',
        'observacion_conciliacion': observacion_conciliacion if tiene_pagos else '',
        'estado_hash': estado_hash_venta_local(venta),
    }


def confirmar_eliminacion_venta_local(venta_id, datos, usuario):
    """Elimina lógicamente una VentaLocal y restituye su stock en una única transacción atómica.
    Idempotente por operacion_id; bloquea reintentos y hace rollback completo ante cualquier error."""
    operacion_id = validar_operacion_id(datos.get('operacion_id'))
    motivo = validar_motivo(datos.get('motivo'), 'eliminación')
    estado_hash_esperado = str(datos.get('estado_hash') or '').strip()

    try:
        with transaction.atomic():
            venta_ref = VentaLocal.all_objects.filter(pk=venta_id).values(
                'pk', 'cliente_id', 'eliminada', 'operacion_eliminacion_id'
            ).first()
            if not venta_ref:
                raise ValueError('La venta local no existe.')

            # Idempotencia por mismo operacion_id
            if venta_ref['operacion_eliminacion_id'] == operacion_id:
                hist = HistorialModificacionVenta.objects.filter(
                    operacion_id=operacion_id, venta_local_id=venta_id
                ).first()
                return {
                    'duplicado': True,
                    'venta_id': venta_id,
                    'historial_id': hist.pk if hist else None,
                }

            # Orden global de locks: Cliente(pk) -> VentaLocal(pk) -> Variante -> VarianteColor -> Producto
            cliente = Cliente.objects.select_for_update().get(pk=venta_ref['cliente_id'])
            venta = VentaLocal.all_objects.select_for_update().get(pk=venta_id)

            if venta.operacion_eliminacion_id == operacion_id:
                hist = HistorialModificacionVenta.objects.filter(
                    operacion_id=operacion_id, venta_local_id=venta_id
                ).first()
                return {
                    'duplicado': True,
                    'venta_id': venta_id,
                    'historial_id': hist.pk if hist else None,
                }

            if venta.eliminada or venta.stock_restituido:
                raise ValueError('Esta venta local ya fue eliminada anteriormente; no se puede volver a restituir stock.')

            if estado_hash_esperado and estado_hash_venta_local(venta) != estado_hash_esperado:
                raise ConflictoConcurrenciaError(
                    'La venta cambió mientras revisabas el resumen. Volvé a abrir la confirmación antes de eliminar.'
                )

            datos_validacion = dict(datos)
            datos_validacion['validar_conciliacion'] = True
            plan = preparar_eliminacion_venta_local(venta, datos_validacion)
            snapshot_anterior = _snapshot_venta_local(venta)

            # 1. Restituir stock exacto de todos los ítems de la venta (solo de esta venta)
            movimientos_aplicados = aplicar_deltas_stock(plan['deltas_tuplas'], estricto=True)

            # 2. Descontar únicamente saldo_pendiente de Cliente.deuda_total (sin tocar monto_pagado)
            saldo_a_descontar = plan['saldo_pendiente_a_descontar']
            if saldo_a_descontar > 0:
                cliente.deuda_total = max(Decimal('0.00'), dinero(cliente.deuda_total) - saldo_a_descontar)
                cliente.save(update_fields=['deuda_total'])

            # 3. Marcar PagoVentaLocal para conciliación separada (NUNCA borrar ni modificar montos)
            if plan['tiene_pagos']:
                venta.pagos.update(
                    estado_conciliacion=plan['estado_conciliacion'],
                    observacion_conciliacion=plan['observacion_conciliacion'],
                )

            # 4. Marcar venta local como eliminada lógicamente
            ahora = timezone.now()
            venta.eliminada = True
            venta.eliminada_en = ahora
            venta.eliminada_por = usuario
            venta.motivo_eliminacion = motivo
            venta.stock_restituido = True
            venta.operacion_eliminacion_id = operacion_id
            venta.save(update_fields=[
                'eliminada',
                'eliminada_en',
                'eliminada_por',
                'motivo_eliminacion',
                'stock_restituido',
                'operacion_eliminacion_id',
            ])

            # 5. Guardar registro inmutable de auditoría
            historial = HistorialModificacionVenta.objects.create(
                tipo_operacion='eliminacion_venta_local',
                venta_local=venta,
                operacion_id=operacion_id,
                usuario=usuario,
                motivo=motivo,
                total_anterior=dinero(venta.total),
                total_nuevo=Decimal('0.00'),
                diferencia_economica=-dinero(venta.total),
                costo_envio_anterior=dinero(venta.costo_envio),
                costo_envio_nuevo=Decimal('0.00'),
                monto_pagado_al_momento=dinero(venta.monto_pagado),
                saldo_pendiente_nuevo=Decimal('0.00'),
                saldo_a_favor_nuevo=Decimal('0.00'),
                datos_anteriores=snapshot_anterior,
                datos_nuevos={
                    'eliminada': True,
                    'eliminada_en': ahora.isoformat(),
                    'saldo_descontado_cliente': str(saldo_a_descontar),
                    'estado_conciliacion_pagos': plan['estado_conciliacion'],
                    'observacion_conciliacion_pagos': plan['observacion_conciliacion'],
                    'stock_restituido': True,
                },
                movimientos_stock=movimientos_aplicados,
            )

            return {
                'duplicado': False,
                'venta_id': venta.pk,
                'historial_id': historial.pk,
                'movimientos_stock': movimientos_aplicados,
                'saldo_descontado_cliente': str(saldo_a_descontar),
                'estado_conciliacion': plan['estado_conciliacion'],
            }
    except IntegrityError:
        venta_existente = VentaLocal.all_objects.filter(
            pk=venta_id, operacion_eliminacion_id=operacion_id
        ).first()
        if venta_existente:
            hist = HistorialModificacionVenta.objects.filter(
                operacion_id=operacion_id, venta_local_id=venta_id
            ).first()
            return {
                'duplicado': True,
                'venta_id': venta_id,
                'historial_id': hist.pk if hist else None,
            }
        raise


# =============================================================================
# C. MODIFICACIÓN DE PEDIDOS WEB (Pedido) Y RECÁLCULO DE ENVÍO
# =============================================================================

def pedido_tiene_envio(pedido):
    return pedido.metodo_entrega in ('flex', 'flex_gratis', 'correo')


def pedido_bloqueado_por_etiqueta_o_tracking(pedido):
    envio = getattr(pedido, 'envio', None)
    if not envio:
        return False, ''
    if envio.estado in ESTADOS_ENVIO_BLOQUEADOS:
        return True, (
            f'No se puede modificar este pedido porque el envío ya está en estado '
            f'"{envio.get_estado_display()}".'
        )
    if envio.etiqueta:
        return True, 'No se puede modificar este pedido porque ya tiene una etiqueta de envío generada.'
    if (envio.tracking or '').strip():
        return True, 'No se puede modificar este pedido porque ya tiene un código de seguimiento asignado.'
    return False, ''


def pedido_tiene_link_mp_pendiente(pedido):
    if pedido.estado != 'pendiente' or pedido.metodo_pago != 'mercado_pago':
        return False
    if not pedido.mercado_pago_referencia:
        return False
    return not Pago.objects.filter(pedido=pedido).exists()


def validar_pedido_editable(pedido):
    """Valida la matriz de restricciones de estado, Mercado Pago y EnvioPedido."""
    if pedido.estado not in ESTADOS_PEDIDO_EDITABLES:
        raise ValueError(
            f'No se puede modificar un pedido en estado "{pedido.get_estado_display()}".'
        )
    if pedido_tiene_link_mp_pendiente(pedido):
        raise ValueError(
            'Este pedido tiene un link de Mercado Pago pendiente de aprobación. '
            'No se puede modificar hasta que el pago se apruebe, venza o se cancele el pedido.'
        )
    if pedido.metodo_pago == 'mercado_pago' and pedido.estado in (
        'aceptado', 'en_preparacion', 'listo_retirar', 'preparando_envio'
    ):
        if not Pago.objects.filter(pedido=pedido).exists():
            raise ValueError(
                'Este pedido figura con Mercado Pago pero no tiene un pago aprobado registrado; '
                'revisalo antes de modificarlo.'
            )
    bloqueado_envio, motivo_envio = pedido_bloqueado_por_etiqueta_o_tracking(pedido)
    if bloqueado_envio:
        raise ValueError(motivo_envio)


def _direccion_actual_pedido(pedido):
    calle_numero = (pedido.calle_numero or '').strip()
    localidad = (pedido.localidad or '').strip()
    provincia = (pedido.provincia or '').strip()
    codigo_postal = (pedido.codigo_postal or '').strip()
    if pedido.direccion:
        if not calle_numero:
            calle_numero = f'{pedido.direccion.calle} {pedido.direccion.numero}'.strip()
        if not localidad:
            localidad = (pedido.direccion.ciudad or '').strip()
        if not provincia:
            provincia = (pedido.direccion.provincia or '').strip()
        if not codigo_postal:
            codigo_postal = (pedido.direccion.codigo_postal or '').strip()
    return {
        'direccion_id': pedido.direccion_id,
        'calle_numero': calle_numero,
        'localidad': localidad,
        'provincia': provincia,
        'codigo_postal': codigo_postal,
        'direccion_info': '' if (pedido.direccion_info or '').strip().lower() == 'none' else (pedido.direccion_info or '').strip(),
        'metodo_entrega': pedido.metodo_entrega,
        'opcion_flex_id': pedido.opcion_flex_id,
        'correo': pedido.correo or '',
        'tipo_correo': pedido.tipo_correo or 'domicilio',
        'tarifa_correo_nombre': pedido.tarifa_correo_nombre or '',
        'servicio_correo': codigo_servicio_correo(pedido.tarifa_correo_nombre) if pedido.metodo_entrega == 'correo' else '',
        'sucursal_correo': pedido.sucursal_correo or '',
        'sucursal_correo_id': pedido.sucursal_correo_id or '',
        'costo_envio': str(dinero(pedido.costo_envio)),
    }


def _snapshot_pedido(pedido):
    items = list(pedido.items.select_related('variante__producto', 'variante__talle').order_by('id'))
    return {
        'pedido_id': pedido.pk,
        'cliente_id': pedido.cliente_id,
        'estado': pedido.estado,
        'total': str(dinero(pedido.total)),
        'monto_pagado': str(dinero(pedido.monto_pagado)),
        'deuda': str(dinero(pedido.deuda)),
        'saldo_a_favor': str(dinero(pedido.saldo_a_favor)),
        'metodo_pago': pedido.metodo_pago or '',
        'codigo_descuento': pedido.codigo_descuento or '',
        'descuento_porcentaje': int(pedido.descuento_porcentaje or 0),
        'descuento_monto': str(dinero(pedido.descuento_monto)),
        'descuento_pago_porcentaje': str(dinero(pedido.descuento_pago_porcentaje)),
        'descuento_pago_monto': str(dinero(pedido.descuento_pago_monto)),
        'stock_descontado': bool(pedido.stock_descontado),
        'envio': _direccion_actual_pedido(pedido),
        'items': [
            {
                'item_id': it.id,
                'producto_id': it.variante.producto_id,
                'producto': it.variante.producto.nombre,
                'variante_id': it.variante_id,
                'talle': it.variante.talle.nombre,
                'color': it.color_nombre or '',
                'cantidad': it.cantidad,
                'precio_unitario': str(dinero(it.precio_unitario)),
                'precio_total': str(dinero(it.precio_total)),
            }
            for it in items
        ],
    }


def estado_hash_pedido(pedido):
    payload = _snapshot_pedido(pedido)
    payload['pago_id'] = getattr(getattr(pedido, 'pago', None), 'id', None)
    payload['pagos_manuales'] = list(
        pedido.pagos_registrados.order_by('id').values_list('id', 'monto')
    )
    payload['cambios_ids'] = list(pedido.cambios.order_by('id').values_list('id', flat=True))
    payload['notas_credito'] = list(
        pedido.notas_credito.order_by('id').values_list('id', 'estado', 'monto')
    )
    envio = getattr(pedido, 'envio', None)
    payload['envio_estado'] = envio.estado if envio else ''
    payload['envio_tracking'] = envio.tracking if envio else ''
    serializado = json.dumps(payload, sort_keys=True, default=str)
    return sha256(serializado.encode('utf-8')).hexdigest()


def _direccion_en_zona_flex_legacy(direccion_obj, zonas_flex):
    import unicodedata

    if not direccion_obj or not zonas_flex:
        return False

    def norm(valor):
        texto = unicodedata.normalize('NFKD', str(valor or ''))
        texto = ''.join(c for c in texto if not unicodedata.combining(c))
        return ' '.join(texto.casefold().split())

    ubicacion = norm(f'{direccion_obj.ciudad} {direccion_obj.provincia} {direccion_obj.codigo_postal}')
    return any(norm(zona) in ubicacion for zona in zonas_flex)


def recalcular_envio_pedido(pedido, datos_envio=None, items_propuestos=None, forzar_recalculo=False):
    """Recalcula el costo de envío para un Pedido web usando los mecanismos reales del proyecto.
    Permite cambiar la modalidad de entrega entre Retiro en local ('local'), Envío Flex ('flex')
    y Correo Argentino ('correo').
    Nunca inventa costos: si la API falla o la dirección está fuera de zona, lanza ValueError."""
    costo_original = dinero(pedido.costo_envio if pedido_tiene_envio(pedido) else Decimal('0.00'))
    actual = _direccion_actual_pedido(pedido)
    datos_envio = datos_envio or {}

    metodo_anterior = pedido.metodo_entrega
    metodo_solicitado_raw = str(datos_envio.get('metodo_entrega') or metodo_anterior).strip()
    if metodo_solicitado_raw not in ('local', 'flex', 'flex_gratis', 'correo'):
        raise ValueError('Modalidad de entrega inválida. Elegí Retiro en local, Envío Flex o Correo Argentino.')

    # Si el pedido era flex_gratis y el cliente no pidió cambiar de familia, conservamos flex_gratis
    if metodo_anterior == 'flex_gratis' and metodo_solicitado_raw == 'flex' and not forzar_recalculo and 'metodo_entrega' not in datos_envio:
        metodo_nuevo = 'flex_gratis'
    else:
        metodo_nuevo = metodo_solicitado_raw

    misma_familia_flex = metodo_anterior in ('flex', 'flex_gratis') and metodo_nuevo in ('flex', 'flex_gratis')
    cambio_metodo = (metodo_nuevo != metodo_anterior) and not misma_familia_flex

    if metodo_nuevo == 'local':
        if not cambio_metodo and any(
            str(datos_envio.get(campo) or '').strip()
            for campo in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'opcion_flex_id', 'sucursal_correo', 'direccion_id')
        ):
            raise ValueError('Este pedido es con retiro en local; cambiá la entrega a Envío Flex o Correo Argentino para cargar una dirección.')
        datos_local = dict(actual)
        if cambio_metodo:
            datos_local.update({
                'direccion_id': None,
                'calle_numero': '',
                'localidad': '',
                'provincia': '',
                'codigo_postal': '',
                'direccion_info': '',
                'metodo_entrega': 'local',
                'opcion_flex_id': None,
                'correo': '',
                'tipo_correo': '',
                'tarifa_correo_nombre': '',
                'servicio_correo': '',
                'sucursal_correo': '',
                'sucursal_correo_id': '',
                'costo_envio': '0.00',
            })
        diferencia_envio = Decimal('0.00') - costo_original
        return {
            'aplica_envio': False,
            'cambio_metodo': cambio_metodo,
            'metodo_entrega_anterior': metodo_anterior,
            'metodo_entrega_nuevo': 'local',
            'envio_modificado': cambio_metodo or diferencia_envio != Decimal('0.00'),
            'costo_original': costo_original,
            'costo_nuevo': Decimal('0.00'),
            'diferencia_envio': diferencia_envio,
            'datos_envio': datos_local,
            'opcion_flex': None,
            'direccion_obj': None,
            'servicios_disponibles': [],
            'detalle_servicio': 'Retiro en local',
        }

    direccion_obj = pedido.direccion
    direccion_id_raw = datos_envio.get('direccion_id')
    if direccion_id_raw is not None and str(direccion_id_raw).strip() != '':
        if str(direccion_id_raw).strip().isdigit():
            direccion_obj = Direccion.objects.filter(
                pk=int(str(direccion_id_raw).strip()),
                cliente_id=pedido.cliente_id,
            ).first()
            if not direccion_obj:
                raise ValueError('La dirección seleccionada no pertenece a la clienta del pedido.')
            calle_numero = f'{direccion_obj.calle} {direccion_obj.numero}'.strip()
            localidad = (direccion_obj.ciudad or '').strip()
            provincia = (direccion_obj.provincia or '').strip()
            codigo_postal = (direccion_obj.codigo_postal or '').strip()
        else:
            raise ValueError('Referencia de dirección inválida.')
    else:
        calle_numero = (
            datos_envio['calle_numero'].strip()
            if 'calle_numero' in datos_envio and datos_envio['calle_numero'] is not None
            else actual['calle_numero']
        )
        localidad = (
            datos_envio['localidad'].strip()
            if 'localidad' in datos_envio and datos_envio['localidad'] is not None
            else actual['localidad']
        )
        provincia = (
            datos_envio['provincia'].strip()
            if 'provincia' in datos_envio and datos_envio['provincia'] is not None
            else actual['provincia']
        )
        codigo_postal = (
            datos_envio['codigo_postal'].strip()
            if 'codigo_postal' in datos_envio and datos_envio['codigo_postal'] is not None
            else actual['codigo_postal']
        )
        # Si se editó manualmente respecto de la FK guardada, desacoplar FK para no mutar users.Direccion
        if direccion_obj and (
            calle_numero != f'{direccion_obj.calle} {direccion_obj.numero}'.strip()
            or localidad != (direccion_obj.ciudad or '').strip()
            or provincia != (direccion_obj.provincia or '').strip()
            or codigo_postal != (direccion_obj.codigo_postal or '').strip()
        ):
            direccion_obj = None

    tipo_correo = (datos_envio.get('tipo_correo') or actual['tipo_correo'] or 'domicilio').strip()
    sucursal_correo = (
        datos_envio['sucursal_correo'].strip()
        if 'sucursal_correo' in datos_envio and datos_envio['sucursal_correo'] is not None
        else actual['sucursal_correo']
    )
    sucursal_correo_id = (
        datos_envio['sucursal_correo_id'].strip()
        if 'sucursal_correo_id' in datos_envio and datos_envio['sucursal_correo_id'] is not None
        else actual['sucursal_correo_id']
    )
    servicio_correo_solicitado = (
        datos_envio.get('servicio_correo') or actual['servicio_correo'] or ''
    ).strip().upper()

    opcion_flex_id_raw = datos_envio.get('opcion_flex_id')
    if opcion_flex_id_raw is not None and str(opcion_flex_id_raw).strip() != '':
        if not str(opcion_flex_id_raw).strip().isdigit():
            raise ValueError('Opción de envío Flex inválida.')
        opcion_flex_id_explicita = int(str(opcion_flex_id_raw).strip())
    else:
        opcion_flex_id_explicita = None

    direccion_cambio = (
        cambio_metodo
        or calle_numero != actual['calle_numero']
        or localidad != actual['localidad']
        or provincia != actual['provincia']
        or normalizar_codigo_postal(codigo_postal) != normalizar_codigo_postal(actual['codigo_postal'])
        or tipo_correo != actual['tipo_correo']
        or sucursal_correo != actual['sucursal_correo']
        or sucursal_correo_id != actual['sucursal_correo_id']
        or (opcion_flex_id_explicita is not None and opcion_flex_id_explicita != actual['opcion_flex_id'])
        or servicio_correo_solicitado != actual['servicio_correo']
    )

    direccion_simulada = SimpleNamespace(
        calle=calle_numero,
        numero='',
        ciudad=localidad,
        provincia=provincia,
        codigo_postal=codigo_postal,
    )

    # 1. ENVÍO FLEX
    if metodo_nuevo in ('flex', 'flex_gratis'):
        if not direccion_cambio and not forzar_recalculo:
            return {
                'aplica_envio': True,
                'cambio_metodo': False,
                'metodo_entrega_anterior': metodo_anterior,
                'metodo_entrega_nuevo': metodo_anterior,
                'envio_modificado': False,
                'costo_original': costo_original,
                'costo_nuevo': costo_original,
                'diferencia_envio': Decimal('0.00'),
                'datos_envio': actual,
                'opcion_flex': pedido.opcion_flex,
                'direccion_obj': direccion_obj,
                'servicios_disponibles': [],
                'detalle_servicio': pedido.opcion_flex.nombre if pedido.opcion_flex else pedido.get_metodo_entrega_display(),
            }

        if not (calle_numero or localidad or codigo_postal):
            raise ValueError('Completá la dirección de envío Flex.')

        opciones_activas = list(OpcionEnvioFlex.objects.filter(activo=True))
        opcion_flex = None
        if opciones_activas:
            if opcion_flex_id_explicita is not None:
                opcion_flex = next((op for op in opciones_activas if op.id == opcion_flex_id_explicita), None)
                if not opcion_flex:
                    raise ValueError('La opción de envío Flex seleccionada no está activa.')
                if not opcion_flex.incluye_direccion(direccion_simulada):
                    raise ValueError(
                        f'La nueva dirección no está dentro de las zonas de {opcion_flex.nombre}.'
                    )
            else:
                # Auto-detectar por zona de la nueva dirección (conservando la actual solo si aún cubre)
                actual_op = next((op for op in opciones_activas if op.id == actual['opcion_flex_id']), None)
                if not cambio_metodo and actual_op and actual_op.incluye_direccion(direccion_simulada):
                    opcion_flex = actual_op
                else:
                    compatibles = [op for op in opciones_activas if op.incluye_direccion(direccion_simulada)]
                    if not compatibles:
                        raise ValueError(
                            'La nueva dirección no corresponde a ninguna zona de Envío Flex configurada; '
                            'no se puede calcular un costo de envío Flex.'
                        )
                    opcion_flex = compatibles[0]
            costo_nuevo = dinero(opcion_flex.costo_actual)
            detalle_servicio = opcion_flex.nombre
        else:
            config_envio = ConfiguracionEnvio.actual()
            if not config_envio.flex_activo:
                raise ValueError('El envío Flex no está activo en la configuración actual.')
            if not _direccion_en_zona_flex_legacy(direccion_simulada, config_envio.zonas_flex_lista):
                raise ValueError('La nueva dirección está fuera de las zonas habilitadas de Envío Flex.')
            costo_nuevo = dinero(config_envio.costo_flex)
            detalle_servicio = 'Envío Flex'

        metodo_persistir = 'flex' if cambio_metodo else metodo_anterior
        datos_result = dict(actual)
        datos_result.update({
            'metodo_entrega': metodo_persistir,
            'direccion_id': direccion_obj.pk if direccion_obj else None,
            'calle_numero': calle_numero,
            'localidad': localidad,
            'provincia': provincia,
            'codigo_postal': codigo_postal,
            'direccion_info': f'{calle_numero}, {localidad}, {provincia} ({codigo_postal})'.strip(' ,()'),
            'opcion_flex_id': opcion_flex.pk if opcion_flex else None,
            'correo': '',
            'tipo_correo': '',
            'tarifa_correo_nombre': '',
            'servicio_correo': '',
            'sucursal_correo': '',
            'sucursal_correo_id': '',
            'costo_envio': str(costo_nuevo),
        })
        return {
            'aplica_envio': True,
            'cambio_metodo': cambio_metodo,
            'metodo_entrega_anterior': metodo_anterior,
            'metodo_entrega_nuevo': metodo_persistir,
            'envio_modificado': cambio_metodo or direccion_cambio or costo_nuevo != costo_original,
            'costo_original': costo_original,
            'costo_nuevo': costo_nuevo,
            'diferencia_envio': costo_nuevo - costo_original,
            'datos_envio': datos_result,
            'opcion_flex': opcion_flex,
            'direccion_obj': direccion_obj,
            'servicios_disponibles': [],
            'detalle_servicio': detalle_servicio,
        }

    # 2. CORREO ARGENTINO
    if metodo_nuevo == 'correo':
        items_actuales_list = list(pedido.items.select_related('variante__producto'))
        items_para_paquete = (
            [SimpleNamespace(variante=l['variante'], cantidad=l['cantidad']) for l in items_propuestos]
            if items_propuestos is not None
            else items_actuales_list
        )
        paquete_cambio = False
        if items_propuestos is not None:
            try:
                paquete_actual = calcular_paquete_envio(items_actuales_list)
                paquete_nuevo = calcular_paquete_envio(items_para_paquete)
                paquete_cambio = paquete_actual != paquete_nuevo
            except ErrorEnvio:
                paquete_cambio = True

        if not direccion_cambio and not paquete_cambio and not forzar_recalculo:
            return {
                'aplica_envio': True,
                'cambio_metodo': False,
                'metodo_entrega_anterior': metodo_anterior,
                'metodo_entrega_nuevo': 'correo',
                'envio_modificado': False,
                'costo_original': costo_original,
                'costo_nuevo': costo_original,
                'diferencia_envio': Decimal('0.00'),
                'datos_envio': actual,
                'opcion_flex': None,
                'direccion_obj': direccion_obj,
                'servicios_disponibles': [],
                'detalle_servicio': pedido.tarifa_correo_nombre or 'Correo Argentino',
            }

        if tipo_correo not in ('domicilio', 'sucursal'):
            raise ValueError('Indicá si la entrega por correo es a domicilio o en sucursal.')
        if tipo_correo == 'domicilio' and not calle_numero:
            raise ValueError('Completá la calle y altura para el envío a domicilio.')
        if tipo_correo == 'sucursal' and not sucursal_correo:
            raise ValueError('Indicá la sucursal de Correo Argentino.')

        cp_norm = normalizar_codigo_postal(codigo_postal)
        if not cp_norm:
            raise ValueError('Indicá un código postal válido para cotizar Correo Argentino.')

        try:
            servicios = cotizar_correo_argentino(cp_norm, tipo_correo, items_para_paquete)
        except ErrorEnvio as error:
            raise ValueError(
                f'No se pudo recalcular el costo de envío con Correo Argentino: {error}'
            ) from error

        disponibles_codigos = {s['codigo']: s for s in servicios}
        if servicio_correo_solicitado and servicio_correo_solicitado in disponibles_codigos:
            elegido = disponibles_codigos[servicio_correo_solicitado]
        elif servicio_correo_solicitado and servicio_correo_solicitado in SERVICIOS_CORREO and (forzar_recalculo or cambio_metodo):
            elegido = servicios[0]
        elif servicio_correo_solicitado and servicio_correo_solicitado not in SERVICIOS_CORREO:
            raise ValueError('El servicio de Correo Argentino seleccionado no es válido.')
        else:
            elegido = servicios[0]

        costo_nuevo = dinero(elegido['precio'])
        datos_result = dict(actual)
        datos_result.update({
            'metodo_entrega': 'correo',
            'direccion_id': direccion_obj.pk if direccion_obj else None,
            'calle_numero': calle_numero,
            'localidad': localidad,
            'provincia': provincia,
            'codigo_postal': cp_norm,
            'direccion_info': (
                f'Sucursal: {sucursal_correo} (CP {cp_norm})'
                if tipo_correo == 'sucursal'
                else f'{calle_numero}, {localidad}, {provincia} ({cp_norm})'.strip(' ,()')
            ),
            'correo': 'correo_argentino',
            'tipo_correo': tipo_correo,
            'tarifa_correo_nombre': elegido['nombre'],
            'servicio_correo': elegido['codigo'],
            'sucursal_correo': sucursal_correo if tipo_correo == 'sucursal' else '',
            'sucursal_correo_id': sucursal_correo_id if tipo_correo == 'sucursal' else '',
            'opcion_flex_id': None,
            'costo_envio': str(costo_nuevo),
        })
        return {
            'aplica_envio': True,
            'cambio_metodo': cambio_metodo,
            'metodo_entrega_anterior': metodo_anterior,
            'metodo_entrega_nuevo': 'correo',
            'envio_modificado': cambio_metodo or direccion_cambio or paquete_cambio or costo_nuevo != costo_original,
            'costo_original': costo_original,
            'costo_nuevo': costo_nuevo,
            'diferencia_envio': costo_nuevo - costo_original,
            'datos_envio': datos_result,
            'opcion_flex': None,
            'direccion_obj': direccion_obj,
            'servicios_disponibles': [
                {
                    'codigo': s['codigo'],
                    'nombre': s['nombre'],
                    'precio': str(dinero(s['precio'])),
                    'plazo': s.get('plazo') or '',
                }
                for s in servicios
            ],
            'detalle_servicio': elegido['nombre'],
        }

    raise ValueError('Método de entrega no soportado para recálculo de envío.')


def _unidades_bloqueadas_pedido_item(item):
    """Unidades ya devueltas por NotaCredito (no anulada) o cambiadas en Cambio sobre este PedidoItem."""
    devueltas = item.devoluciones.exclude(nota_credito__estado='anulada').aggregate(
        total=Sum('cantidad')
    )['total'] or 0
    return devueltas + unidades_cambiadas(item)


def _validar_y_preparar_lineas_pedido(pedido, items_input):
    if not isinstance(items_input, list) or not items_input:
        raise ValueError('El pedido debe conservar al menos un producto.')

    existentes_por_id = {
        it.id: it
        for it in pedido.items.select_related('variante__producto', 'variante__talle')
    }
    lineas_normalizadas = []
    cambios_detalle = []
    ids_conservados = set()

    for entrada in items_input:
        if not isinstance(entrada, dict):
            raise ValueError('Formato de ítems inválido.')
        cantidad = _leer_cantidad_positiva(entrada.get('cantidad'))
        if not cantidad:
            raise ValueError('Todas las cantidades deben ser números enteros mayores a cero.')

        item_id_raw = entrada.get('item_id')
        item_existente = None
        if item_id_raw is not None and str(item_id_raw).strip() != '':
            if not str(item_id_raw).strip().isdigit():
                raise ValueError('Referencia de ítem inválida.')
            item_existente = existentes_por_id.get(int(str(item_id_raw).strip()))
            if not item_existente:
                raise ValueError('Uno de los ítems indicados no pertenece a este pedido.')
            if item_existente.id in ids_conservados:
                raise ValueError('Hay ítems duplicados en la solicitud de modificación.')
            ids_conservados.add(item_existente.id)

        variante_id_raw = str(entrada.get('variante_id') or '').strip()
        if not variante_id_raw.isdigit():
            raise ValueError('Seleccioná un producto y talle válido.')
        variante = (
            Variante.objects.select_related('producto', 'talle')
            .filter(pk=int(variante_id_raw))
            .first()
        )
        if not variante:
            raise ValueError('La variante seleccionada no existe.')

        color_input = (entrada.get('color') or '').strip()
        cambio_variante = item_existente is None or item_existente.variante_id != variante.id

        # Proteger ítems que tienen NotaCreditoItem (PROTECT) o Cambio
        if item_existente is not None:
            bloqueadas = _unidades_bloqueadas_pedido_item(item_existente)
            tiene_nc = item_existente.devoluciones.exists()
            color_ant = (item_existente.color_nombre or '').strip()
            if (tiene_nc or bloqueadas > 0) and (
                cambio_variante or color_input.casefold() != color_ant.casefold()
            ):
                raise ValueError(
                    f'No se puede cambiar la variante o el color de {item_existente.variante.producto.nombre} '
                    'porque tiene notas de crédito o cambios registrados.'
                )
            if cantidad < bloqueadas:
                raise ValueError(
                    f'No se puede bajar la cantidad de {item_existente.variante.producto.nombre} '
                    f'por debajo de {bloqueadas} unidad(es) ya devueltas o cambiadas.'
                )

        if cambio_variante:
            _validar_variante_agregable(variante)
            color_canonico = _resolver_color_canonico_item(variante, color_input)
            precio_unitario = dinero(precio_unitario_vigente(variante))
        else:
            color_ant = (item_existente.color_nombre or '').strip()
            if color_input.casefold() != color_ant.casefold():
                color_canonico = _resolver_color_canonico_item(variante, color_input)
            else:
                color_canonico = _resolver_color_canonico_item(variante, item_existente.color_nombre)
            # Misma variante: conserva siempre el precio histórico (no hay edición manual de precio)
            precio_unitario = dinero(item_existente.precio_unitario)

        precio_total = dinero(precio_unitario * cantidad)
        lineas_normalizadas.append({
            'item_existente': item_existente,
            'variante': variante,
            'color_nombre': color_canonico,
            'cantidad': cantidad,
            'precio_unitario': precio_unitario,
            'precio_total': precio_total,
        })

        if item_existente is None:
            cambios_detalle.append({
                'tipo': 'agregado',
                'descripcion': f'{variante.producto.nombre} · Talle {variante.talle.nombre}' + (f' · {color_canonico}' if color_canonico else ''),
                'cantidad_anterior': 0,
                'cantidad_nueva': cantidad,
                'precio_anterior': None,
                'precio_nuevo': str(precio_unitario),
            })
        else:
            color_ant = (item_existente.color_nombre or '').strip()
            if (
                item_existente.variante_id != variante.id
                or color_ant.casefold() != color_canonico.casefold()
                or item_existente.cantidad != cantidad
            ):
                cambios_detalle.append({
                    'tipo': 'modificado',
                    'descripcion_anterior': (
                        f'{item_existente.variante.producto.nombre} · Talle {item_existente.variante.talle.nombre}'
                        + (f' · {color_ant}' if color_ant else '')
                    ),
                    'descripcion_nueva': (
                        f'{variante.producto.nombre} · Talle {variante.talle.nombre}'
                        + (f' · {color_canonico}' if color_canonico else '')
                    ),
                    'cantidad_anterior': item_existente.cantidad,
                    'cantidad_nueva': cantidad,
                    'precio_anterior': str(dinero(item_existente.precio_unitario)),
                    'precio_nuevo': str(precio_unitario),
                })

    for item_id, item_ant in existentes_por_id.items():
        if item_id not in ids_conservados:
            if item_ant.devoluciones.exists() or _unidades_bloqueadas_pedido_item(item_ant) > 0:
                raise ValueError(
                    f'No se puede eliminar {item_ant.variante.producto.nombre} del pedido porque '
                    'tiene notas de crédito o cambios asociados.'
                )
            color_ant = (item_ant.color_nombre or '').strip()
            cambios_detalle.append({
                'tipo': 'eliminado',
                'descripcion': (
                    f'{item_ant.variante.producto.nombre} · Talle {item_ant.variante.talle.nombre}'
                    + (f' · {color_ant}' if color_ant else '')
                ),
                'cantidad_anterior': item_ant.cantidad,
                'cantidad_nueva': 0,
                'precio_anterior': str(dinero(item_ant.precio_unitario)),
                'precio_nuevo': None,
            })

    return lineas_normalizadas, cambios_detalle


def _ajuste_cambios_previos_pedido(pedido):
    """Si el pedido tiene cambios previos que sumaron una diferencia a pedido.total sin modificar
    PedidoItem, conserva ese ajuste neto para no borrarlo al editar el pedido."""
    if not pedido.cambios.exists():
        return Decimal('0.00')
    subtotal_actual = sum((dinero(it.precio_total) for it in pedido.items.all()), Decimal('0.00'))
    descuento_cupon_actual = dinero(pedido.descuento_monto)
    base_actual = calcular_totales(
        subtotal_actual,
        dinero(pedido.costo_envio),
        dinero(pedido.descuento_pago_porcentaje),
        descuento_cupon_actual,
    )['total']
    ajuste = dinero(pedido.total) - dinero(base_actual)
    return ajuste if ajuste > Decimal('0.00') else Decimal('0.00')


def preparar_modificacion_pedido(pedido, datos):
    """Valida una modificación propuesta sobre Pedido web (ítems y/o envío) sin guardar nada."""
    validar_pedido_editable(pedido)

    items_input = datos.get('items')
    lineas_propuestas, cambios_detalle = _validar_y_preparar_lineas_pedido(pedido, items_input)

    # Recálculo de envío (solo aplica si el pedido tiene envío)
    datos_envio_input = datos.get('envio') if isinstance(datos.get('envio'), dict) else {}
    envio_plan = recalcular_envio_pedido(
        pedido,
        datos_envio=datos_envio_input,
        items_propuestos=lineas_propuestas,
        forzar_recalculo=bool(datos.get('forzar_recalculo_envio')),
    )

    # Stock: solo movemos si pedido.stock_descontado == True
    deltas_tuplas = []
    movimientos_previstos = []
    if pedido.stock_descontado:
        deltas_brutos = []
        for item_ant in pedido.items.select_related('variante__producto', 'variante__talle'):
            color_ant = _resolver_color_canonico_item(item_ant.variante, item_ant.color_nombre)
            deltas_brutos.append((item_ant.variante, -item_ant.cantidad, color_ant))
        for linea in lineas_propuestas:
            deltas_brutos.append((linea['variante'], linea['cantidad'], linea['color_nombre']))
        deltas_tuplas, movimientos_previstos = _consolidar_deltas_preview(deltas_brutos)
    else:
        # Si el stock no estaba descontado, nunca devolvemos; solo validamos disponibilidad de nuevos/subas
        existentes_por_id = {it.id: it for it in pedido.items.all()}
        for linea in lineas_propuestas:
            ex = linea['item_existente']
            if ex is None or ex.variante_id != linea['variante'].id or linea['cantidad'] > ex.cantidad:
                diff = linea['cantidad'] if (ex is None or ex.variante_id != linea['variante'].id) else (linea['cantidad'] - ex.cantidad)
                validar_stock(linea['variante'], diff, linea['color_nombre'] or None)

    subtotal_nuevo = sum((linea['precio_total'] for linea in lineas_propuestas), Decimal('0.00'))
    descuento_cupon_pct = int(pedido.descuento_porcentaje or 0)
    if descuento_cupon_pct > 0:
        descuento_cupon_nuevo = min(
            dinero(subtotal_nuevo * Decimal(descuento_cupon_pct) / Decimal('100')),
            subtotal_nuevo,
        )
    else:
        descuento_cupon_nuevo = min(dinero(pedido.descuento_monto), subtotal_nuevo)

    porcentaje_pago_hist = dinero(pedido.descuento_pago_porcentaje)
    totales = calcular_totales(
        subtotal_nuevo,
        envio_plan['costo_nuevo'],
        porcentaje_pago_hist,
        descuento_cupon_nuevo,
    )
    ajuste_cambios = _ajuste_cambios_previos_pedido(pedido)
    total_nuevo = dinero(totales['total'] + ajuste_cambios)

    # No bajar total por debajo de notas de crédito activas/usadas emitidas
    nc_emitidas = (
        pedido.notas_credito.filter(estado__in=('vigente', 'usada')).aggregate(total=Sum('monto'))['total']
        or Decimal('0.00')
    )
    if total_nuevo < nc_emitidas:
        raise ValueError(
            f'El nuevo total (${total_nuevo}) no puede ser menor a las notas de crédito '
            f'vigentes o usadas emitidas sobre este pedido (${dinero(nc_emitidas)}).'
        )

    if not cambios_detalle and not envio_plan['envio_modificado']:
        raise ValueError('No realizaste ningún cambio en los productos ni en el envío del pedido.')

    eco = resumen_economico(pedido.total, total_nuevo, pedido.monto_pagado)
    return {
        'lineas': lineas_propuestas,
        'cambios_detalle': cambios_detalle,
        'envio_plan': envio_plan,
        'deltas_tuplas': deltas_tuplas,
        'movimientos_previstos': movimientos_previstos,
        'subtotal_nuevo': subtotal_nuevo,
        'descuento_monto_nuevo': descuento_cupon_nuevo,
        'descuento_pago_porcentaje': porcentaje_pago_hist,
        'descuento_pago_monto_nuevo': dinero(totales['descuento']),
        'ajuste_cambios': ajuste_cambios,
        'total_nuevo': total_nuevo,
        'economico': eco,
        'estado_hash': estado_hash_pedido(pedido),
    }


def confirmar_modificacion_pedido(pedido_id, datos, usuario):
    """Aplica la modificación de Pedido web en una única transacción atómica e idempotente.
    Nunca modifica Pago (Mercado Pago) ni PagoPedido ni genera cobros/devoluciones automáticas."""
    operacion_id = validar_operacion_id(datos.get('operacion_id'))
    motivo = validar_motivo(datos.get('motivo'), 'modificación', obligatorio=False)
    estado_hash_esperado = str(datos.get('estado_hash') or '').strip()

    try:
        with transaction.atomic():
            existente = HistorialModificacionVenta.objects.filter(operacion_id=operacion_id).first()
            if existente:
                if existente.pedido_id != pedido_id or existente.tipo_operacion != 'modificacion_pedido':
                    raise ValueError('Identificador de operación inválido.')
                return {
                    'duplicado': True,
                    'historial_id': existente.pk,
                    'pedido_id': pedido_id,
                }

            pedido_ref = Pedido.objects.filter(pk=pedido_id).values('pk', 'cliente_id').first()
            if not pedido_ref:
                raise ValueError('El pedido no existe.')

            # Orden global de locks: Cliente(pk) -> Pedido(pk) -> Variante -> VarianteColor -> Producto
            Cliente.objects.select_for_update().get(pk=pedido_ref['cliente_id'])
            pedido = (
                Pedido.objects.select_for_update(of=('self',))
                .select_related('envio', 'direccion', 'opcion_flex')
                .get(pk=pedido_id)
            )

            if estado_hash_esperado and estado_hash_pedido(pedido) != estado_hash_esperado:
                raise ConflictoConcurrenciaError(
                    'El pedido cambió mientras revisabas el resumen. Volvé a previsualizar antes de confirmar.'
                )

            plan = preparar_modificacion_pedido(pedido, datos)
            snapshot_anterior = _snapshot_pedido(pedido)
            total_anterior = dinero(pedido.total)
            costo_envio_anterior = dinero(pedido.costo_envio)

            movimientos_aplicados = []
            if pedido.stock_descontado and plan['deltas_tuplas']:
                movimientos_aplicados = aplicar_deltas_stock(plan['deltas_tuplas'], estricto=True)

            ids_actualizados = []
            for linea in plan['lineas']:
                item_ex = linea['item_existente']
                if item_ex is not None:
                    item_ex.variante = linea['variante']
                    item_ex.color_nombre = linea['color_nombre']
                    item_ex.cantidad = linea['cantidad']
                    item_ex.precio_unitario = linea['precio_unitario']
                    item_ex.precio_total = linea['precio_total']
                    item_ex.save(update_fields=[
                        'variante', 'color_nombre', 'cantidad', 'precio_unitario', 'precio_total'
                    ])
                    ids_actualizados.append(item_ex.pk)
                else:
                    nuevo = PedidoItem.objects.create(
                        pedido=pedido,
                        variante=linea['variante'],
                        color_nombre=linea['color_nombre'],
                        cantidad=linea['cantidad'],
                        precio_unitario=linea['precio_unitario'],
                        precio_total=linea['precio_total'],
                    )
                    ids_actualizados.append(nuevo.pk)

            pedido.items.exclude(pk__in=ids_actualizados).delete()

            # Actualizar modalidad de entrega y envío si corresponde
            envio_plan = plan['envio_plan']
            if envio_plan['envio_modificado']:
                d_env = envio_plan['datos_envio']
                metodo_nuevo = envio_plan['metodo_entrega_nuevo']
                pedido.metodo_entrega = metodo_nuevo
                pedido.costo_envio = envio_plan['costo_nuevo']

                envio_obj = getattr(pedido, 'envio', None)
                if metodo_nuevo == 'local':
                    pedido.direccion = None
                    pedido.calle_numero = None
                    pedido.localidad = None
                    pedido.provincia = None
                    pedido.codigo_postal = None
                    pedido.direccion_info = None
                    pedido.opcion_flex = None
                    pedido.correo = None
                    pedido.tipo_correo = None
                    pedido.tarifa_correo_nombre = None
                    pedido.sucursal_correo = None
                    pedido.sucursal_correo_id = None
                    if envio_obj is not None:
                        envio_obj.delete()
                    if pedido.estado == 'preparando_envio':
                        pedido.estado = 'en_preparacion'
                else:
                    pedido.direccion = envio_plan['direccion_obj']
                    pedido.calle_numero = d_env['calle_numero'] or None
                    pedido.localidad = d_env['localidad'] or None
                    pedido.provincia = d_env['provincia'] or None
                    pedido.codigo_postal = d_env['codigo_postal'] or None
                    pedido.direccion_info = d_env['direccion_info'] or None
                    pedido.opcion_flex = envio_plan['opcion_flex']
                    if metodo_nuevo == 'correo':
                        pedido.correo = 'correo_argentino'
                        pedido.tipo_correo = d_env['tipo_correo'] or None
                        pedido.tarifa_correo_nombre = d_env['tarifa_correo_nombre'] or None
                        pedido.sucursal_correo = d_env['sucursal_correo'] or None
                        pedido.sucursal_correo_id = d_env['sucursal_correo_id'] or None
                    else:
                        pedido.correo = None
                        pedido.tipo_correo = None
                        pedido.tarifa_correo_nombre = None
                        pedido.sucursal_correo = None
                        pedido.sucursal_correo_id = None

                    proveedor_nuevo = 'correo_argentino' if metodo_nuevo == 'correo' else 'flex'
                    tipo_entrega_nuevo = (d_env['tipo_correo'] or 'domicilio') if metodo_nuevo == 'correo' else 'domicilio'
                    sucursal_nueva = (d_env['sucursal_correo'] or None) if metodo_nuevo == 'correo' else None
                    sucursal_id_nueva = (d_env['sucursal_correo_id'] or None) if metodo_nuevo == 'correo' else None
                    if envio_obj is not None:
                        envio_obj.proveedor = proveedor_nuevo
                        envio_obj.costo = envio_plan['costo_nuevo']
                        envio_obj.tipo_entrega = tipo_entrega_nuevo
                        envio_obj.sucursal = sucursal_nueva
                        envio_obj.sucursal_id = sucursal_id_nueva
                        envio_obj.save(update_fields=['proveedor', 'costo', 'tipo_entrega', 'sucursal', 'sucursal_id', 'updated_at'])
                    else:
                        EnvioPedido.objects.create(
                            pedido=pedido,
                            proveedor=proveedor_nuevo,
                            tipo_entrega=tipo_entrega_nuevo,
                            costo=envio_plan['costo_nuevo'],
                            sucursal=sucursal_nueva,
                            sucursal_id=sucursal_id_nueva,
                        )
                    if pedido.estado == 'listo_retirar':
                        pedido.estado = 'en_preparacion'

            eco = plan['economico']
            pedido.descuento_monto = plan['descuento_monto_nuevo']
            pedido.descuento_pago_monto = plan['descuento_pago_monto_nuevo']
            pedido.total = eco['total_nuevo']
            pedido.deuda = eco['saldo_pendiente']
            # NUNCA modificar Pago, PagoPedido ni pedido.monto_pagado
            pedido.save()

            snapshot_nuevo = _snapshot_pedido(pedido)
            historial = HistorialModificacionVenta.objects.create(
                tipo_operacion='modificacion_pedido',
                pedido=pedido,
                operacion_id=operacion_id,
                usuario=usuario,
                motivo=motivo,
                total_anterior=total_anterior,
                total_nuevo=eco['total_nuevo'],
                diferencia_economica=eco['diferencia_economica'],
                costo_envio_anterior=costo_envio_anterior,
                costo_envio_nuevo=dinero(pedido.costo_envio),
                monto_pagado_al_momento=eco['monto_pagado'],
                saldo_pendiente_nuevo=eco['saldo_pendiente'],
                saldo_a_favor_nuevo=eco['saldo_a_favor'],
                datos_anteriores=snapshot_anterior,
                datos_nuevos=snapshot_nuevo,
                movimientos_stock=movimientos_aplicados,
            )

            return {
                'duplicado': False,
                'historial_id': historial.pk,
                'pedido_id': pedido.pk,
                'economico': serializar_resumen_economico(eco),
                'envio': {
                    'costo_original': str(costo_envio_anterior),
                    'costo_nuevo': str(dinero(pedido.costo_envio)),
                    'diferencia_envio': str(dinero(pedido.costo_envio) - costo_envio_anterior),
                },
                'movimientos_stock': movimientos_aplicados,
            }
    except IntegrityError:
        existente = HistorialModificacionVenta.objects.filter(
            operacion_id=operacion_id,
            pedido_id=pedido_id,
            tipo_operacion='modificacion_pedido',
        ).first()
        if existente:
            return {
                'duplicado': True,
                'historial_id': existente.pk,
                'pedido_id': pedido_id,
            }
        raise

from django.contrib import admin
from .models import (
    Pedido,
    PedidoItem,
    Pago,
    PagoPedido,
    Gasto,
    Cambio,
    CambioLinea,
    NotaCredito,
    VentaLocal,
    VentaLocalItem,
    PagoVentaLocal,
    HistorialModificacionVenta,
    ConfiguracionEnvio,
    ConfiguracionPago,
    PlanCuotasMercadoPago,
    EnvioPedido,
    ConfiguracionPaquete,
)
from productos.models import Producto

admin.site.register(VentaLocalItem)


class CambioInlineVentaLocal(admin.TabularInline):
    model = Cambio
    extra = 0
    fk_name = 'venta_local'
    fields = ('producto_devuelto', 'variante_devuelta', 'cantidad_devuelta',
              'producto_entregado', 'variante_entregada', 'cantidad_entregada', 'motivo', 'fecha')
    readonly_fields = ('fecha',)


class CambioLineaInline(admin.TabularInline):
    model = CambioLinea
    extra = 0
    fields = ('lado', 'producto', 'variante', 'color', 'cantidad', 'precio_lista', 'precio_unitario')


@admin.register(Cambio)
class CambioAdmin(admin.ModelAdmin):
    list_display = ('id', 'fecha', 'venta_local', 'pedido', 'diferencia')
    inlines = [CambioLineaInline]


class NotaCreditoInlineVentaLocal(admin.TabularInline):
    model = NotaCredito
    extra = 0
    fk_name = 'venta_local'
    fields = ('monto', 'motivo', 'estado', 'pedido_uso', 'fecha_uso', 'fecha_creacion')
    readonly_fields = ('fecha_creacion',)


@admin.register(VentaLocal)
class VentaLocalAdmin(admin.ModelAdmin):
    list_display = ('id', 'cliente', 'total', 'monto_pagado', 'saldo_pendiente', 'estado_pago', 'eliminada', 'stock_restituido', 'created_at')
    list_filter = ('eliminada', 'estado_pago', 'metodo_pago', 'created_at')
    search_fields = ('id', 'cliente__dni', 'cliente__user__first_name', 'cliente__user__last_name', 'cliente__user__email')
    readonly_fields = ('eliminada_en', 'eliminada_por', 'operacion_eliminacion_id', 'created_at')
    inlines = [CambioInlineVentaLocal, NotaCreditoInlineVentaLocal]

    def get_queryset(self, request):
        # Acceso restringido de auditoría: permite inspeccionar ventas eliminadas lógicamente
        return VentaLocal.all_objects.all()

    def has_delete_permission(self, request, obj=None):
        # La eliminación física sin restitución de stock queda deshabilitada; usar la eliminación segura del panel.
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


@admin.register(PagoVentaLocal)
class PagoVentaLocalAdmin(admin.ModelAdmin):
    list_display = ('id', 'venta', 'monto', 'metodo_pago', 'retencion', 'estado_conciliacion', 'fecha')
    list_filter = ('estado_conciliacion', 'metodo_pago', 'fecha')
    search_fields = ('venta__id', 'venta__cliente__dni', 'observacion_conciliacion')
    readonly_fields = ('venta', 'monto', 'fecha', 'metodo_pago', 'retencion', 'retencion_porcentaje', 'retencion_origen')

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


@admin.register(HistorialModificacionVenta)
class HistorialModificacionVentaAdmin(admin.ModelAdmin):
    list_display = ('id', 'tipo_operacion', 'pedido', 'venta_local', 'usuario', 'total_anterior', 'total_nuevo', 'diferencia_economica', 'fecha')
    list_filter = ('tipo_operacion', 'fecha')
    search_fields = ('pedido__id', 'venta_local__id', 'motivo', 'operacion_id', 'usuario__username')
    readonly_fields = (
        'tipo_operacion', 'pedido', 'venta_local', 'operacion_id', 'usuario', 'fecha', 'motivo',
        'total_anterior', 'total_nuevo', 'diferencia_economica',
        'costo_envio_anterior', 'costo_envio_nuevo',
        'monto_pagado_al_momento', 'saldo_pendiente_nuevo', 'saldo_a_favor_nuevo',
        'datos_anteriores', 'datos_nuevos', 'movimientos_stock',
    )

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


@admin.register(ConfiguracionEnvio)
class ConfiguracionEnvioAdmin(admin.ModelAdmin):
    list_display = ('id', 'flex_activo', 'flex_gratis', 'precio_flex', 'correo_activo', 'correo_gratis', 'precio_correo', 'zonas_disponibles')
    fields = ('flex_activo', 'flex_gratis', 'precio_flex', 'zonas_flex', 'correo_activo', 'correo_gratis', 'precio_correo')

    def zonas_disponibles(self, obj):
        zonas = obj.zonas_flex_lista
        return ', '.join(zonas) if zonas else 'Sin zonas cargadas'

    zonas_disponibles.short_description = 'Zonas Flex'

    def has_add_permission(self, request):
        if ConfiguracionEnvio.objects.exists():
            return False
        return super().has_add_permission(request)


@admin.register(ConfiguracionPaquete)
class ConfiguracionPaqueteAdmin(admin.ModelAdmin):
    """Peso y medidas de los paquetes chico, mediano y grande para cotizar Correo Argentino."""
    list_display = ('tamano', 'peso_gramos', 'alto_cm', 'ancho_cm', 'largo_cm')
    fields = ('tamano', 'peso_gramos', 'alto_cm', 'ancho_cm', 'largo_cm')

    def get_readonly_fields(self, request, obj=None):
        # El tamaño de una configuración ya cargada no se cambia: se editan sus medidas
        return ('tamano',) if obj else ()

    def has_add_permission(self, request):
        # Solo se puede agregar un tamaño que falte (hay uno por cada opción del producto)
        if ConfiguracionPaquete.objects.count() >= len(Producto.TAMANOS_PAQUETE):
            return False
        return super().has_add_permission(request)

    def has_delete_permission(self, request, obj=None):
        # Sin los tres tamaños no se puede cotizar el envío
        return False


class PlanCuotasMercadoPagoInline(admin.TabularInline):
    model = PlanCuotasMercadoPago
    extra = 1


@admin.register(ConfiguracionPago)
class ConfiguracionPagoAdmin(admin.ModelAdmin):
    inlines = [PlanCuotasMercadoPagoInline]
    list_display = ('id', 'mercado_pago_activo', 'transferencia_activa', 'alias', 'cvu')

    def has_add_permission(self, request):
        if ConfiguracionPago.objects.exists():
            return False
        return super().has_add_permission(request)
class CambioInlinePedido(admin.TabularInline):
    model = Cambio
    extra = 0
    fk_name = 'pedido'
    fields = ('producto_devuelto', 'variante_devuelta', 'cantidad_devuelta',
              'producto_entregado', 'variante_entregada', 'cantidad_entregada', 'motivo', 'fecha')
    readonly_fields = ('fecha',)


class NotaCreditoInlinePedido(admin.TabularInline):
    model = NotaCredito
    extra = 0
    fk_name = 'pedido'
    fields = ('monto', 'motivo', 'estado', 'pedido_uso', 'fecha_uso', 'fecha_creacion')
    readonly_fields = ('fecha_creacion',)


@admin.register(Pedido)
class PedidoAdmin(admin.ModelAdmin):
    list_display = ('id', 'cliente', 'total', 'tipo_venta', 'estado', 'created_at')
    list_filter = ('estado', 'tipo_venta', 'created_at')
    search_fields = ('id', 'cliente__dni', 'cliente__user__username', 'cliente__user__first_name')
    readonly_fields = ('created_at',)
    ordering = ('-created_at',)
    inlines = [CambioInlinePedido, NotaCreditoInlinePedido]

    def has_delete_permission(self, request, obj=None):
        # Prohibición expresa: los pedidos web no pueden eliminarse ni desde Django Admin.
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


@admin.register(PedidoItem)
class PedidoItemAdmin(admin.ModelAdmin):
    list_display = ('id', 'pedido', 'variante', 'cantidad', 'precio_total')
    list_filter = ('pedido__estado',)
    search_fields = ('pedido__id', 'variante__producto__nombre')

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop('delete_selected', None)
        return actions


@admin.register(Pago)
class PagoAdmin(admin.ModelAdmin):
    list_display = ('id', 'pedido', 'metodo', 'monto', 'fecha_pago')
    list_filter = ('metodo', 'fecha_pago')
    search_fields = ('pedido__id',)
    readonly_fields = ('fecha_pago',)


@admin.register(EnvioPedido)
class EnvioPedidoAdmin(admin.ModelAdmin):
    list_display = ('id', 'pedido', 'proveedor', 'tipo_entrega', 'estado', 'tracking', 'costo', 'updated_at')
    list_filter = ('proveedor', 'tipo_entrega', 'estado', 'created_at')
    search_fields = ('pedido__id', 'tracking', 'pedido__cliente__dni', 'pedido__cliente__user__email')
    readonly_fields = ('created_at', 'updated_at')


@admin.register(Gasto)
class GastoAdmin(admin.ModelAdmin):
    list_display = ('id', 'descripcion', 'monto', 'fecha')
    list_filter = ('fecha', 'created_at')
    search_fields = ('descripcion',)
    readonly_fields = ('created_at',)

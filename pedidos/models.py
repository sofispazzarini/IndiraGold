from decimal import Decimal
from config.textos import capitalizar_texto
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from django.db import models
from users.models import Cliente
from productos.models import Producto
from productos.models import Variante


class Pedido(models.Model):
    ESTADOS = (
        ('pendiente', 'Pendiente de confirmación'),
        ('aceptado', 'Pago aceptado'),

        ('en_preparacion', 'En preparación'),

        # retiro local
        ('listo_retirar', 'Listo para retirar'),

        # envío
        ('preparando_envio', 'Preparando envío'),
        ('enviado', 'Paquete enviado'),

        ('entregado', 'Entregado'),

        ('rechazado', 'Pago rechazado'),
        ('cancelado', 'Cancelado'),
        ('vencido', 'Vencido'),
    )
    TRANSICIONES = {

        'pendiente': [
            'aceptado',
            'rechazado',
            'cancelado',
            'vencido',
        ],

        'aceptado': [
            'en_preparacion',
            'cancelado',
        ],

        'en_preparacion': [
            'listo_retirar',
            'preparando_envio',
            'cancelado',
        ],

        'preparando_envio': [
            'enviado',
            'cancelado',
        ],

        'enviado': [
            'entregado'
        ],

        'listo_retirar': [
            'entregado',
            'cancelado',
        ],

        # Pago que llegó tarde: se puede reactivar si todavía hay stock (se vuelve a descontar)
        'vencido': [
            'aceptado',
        ],
    }
    # Estados de un pedido confirmado (pago aceptado en adelante): cuentan como venta y admiten
    # cambios y notas de crédito. Si el stock está descontado o no lo indica stock_descontado
    # (un pendiente nuevo ya tiene sus unidades reservadas).
    ESTADOS_CON_STOCK_DESCONTADO = (
        'aceptado',
        'en_preparacion',
        'listo_retirar',
        'preparando_envio',
        'enviado',
        'entregado',
    )
    ESTADOS_FINALES = ('entregado', 'rechazado', 'cancelado', 'vencido')
    TIPOS_VENTA = (
        ('online', 'Online'),
        ('presencial', 'Presencial'),
        ('encargo', 'Encargo'),
    )
    METODOS_ENTREGA = (
        ('local', 'Retiro en Local (Gratis)'),
        ('flex_gratis', 'Envio Flex Gratis'),
        ('flex', 'Envio Flex'),
        ('correo', 'Envio por Correo'),
    )
    METODOS_PAGO = (
        ('efectivo', 'Efectivo'),
        ('mercado_pago', 'Mercado Pago'),
        ('mercado_pago_qr', 'Mercado Pago QR'),
        ('tarjeta', 'Tarjeta'),
        ('transferencia', 'Transferencia bancaria'),
    )
    metodo_entrega = models.CharField(max_length=20, choices=METODOS_ENTREGA, default='local')

    def estados_siguientes(self):
        """Estados a los que se puede pasar desde el actual (según el método de entrega)."""
        siguientes = list(self.TRANSICIONES.get(self.estado, []))
        if self.metodo_entrega == 'local':
            return [estado for estado in siguientes if estado != 'preparando_envio']
        return [estado for estado in siguientes if estado != 'listo_retirar']

    @property
    def opciones_estado(self):
        """(valor, etiqueta) del estado actual y de los estados a los que puede pasar."""
        nombres = dict(self.ESTADOS)
        return [(self.estado, nombres.get(self.estado, self.estado))] + [
            (estado, nombres[estado]) for estado in self.estados_siguientes()
        ]

    @property
    def es_final(self):
        # Vencido es final salvo que se pueda reactivar (pasarlo a Pago aceptado)
        return self.estado in self.ESTADOS_FINALES and not self.estados_siguientes()
    costo_envio = models.DecimalField(max_digits=10, decimal_places=2, default=0.00)
    opcion_flex = models.ForeignKey(
        'OpcionEnvioFlex',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        help_text='Opción de Flex seleccionada'
    )
    codigo_postal = models.CharField(max_length=10, blank=True, null=True)
    localidad = models.CharField(max_length=100, blank=True, null=True)
    provincia = models.CharField(max_length=50, blank=True, null=True)
    calle_numero = models.CharField(max_length=255, blank=True, null=True)
    cliente = models.ForeignKey(Cliente, on_delete=models.CASCADE)
    total = models.DecimalField(max_digits=10, decimal_places=2)
    codigo_descuento = models.CharField(max_length=40, blank=True, null=True)
    descuento_porcentaje = models.PositiveIntegerField(default=0)
    descuento_monto = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    descuento_pago_porcentaje = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    descuento_pago_monto = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tipo_venta = models.CharField(
        max_length=30,
        choices=TIPOS_VENTA
    )
    estado = models.CharField(
        max_length=20,
        choices=ESTADOS,
        default='pendiente'
    )
    metodo_pago = models.CharField(max_length=20, choices=METODOS_PAGO, null=True, blank=True)
    mercado_pago_referencia = models.CharField(max_length=100, null=True, blank=True, unique=True, editable=False)
    # True mientras las unidades del pedido están descontadas del stock (reservadas o vendidas).
    # Es la marca que evita descontar o reponer dos veces.
    stock_descontado = models.BooleanField(default=False)
    monto_pagado = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    deuda = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    es_presencial = models.BooleanField(default=False)
    es_regalo = models.BooleanField(default=False)
    fecha_creacion = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    direccion_info = models.TextField(blank=True, null=True, help_text="Información de dirección del envío")
    correo = models.CharField(
        max_length=50,
        blank=True,
        null=True
    )

    tipo_correo = models.CharField(
        max_length=20,
        blank=True,
        null=True
    )

    tarifa_correo_nombre = models.CharField(
        max_length=100,
        blank=True,
        null=True,
        help_text='Nombre del servicio de envío seleccionado'
    )

    sucursal_correo = models.CharField(
        max_length=255,
        blank=True,
        null=True
    )

    sucursal_correo_id = models.CharField(
        max_length=50,
        blank=True,
        null=True,
        help_text='ID de la sucursal para PAQ.AR'
    )

    direccion = models.ForeignKey(
        'users.Direccion',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )

    @property
    def saldo_a_favor(self):
        return max(
            (self.monto_pagado or Decimal('0.00')) - (self.total or Decimal('0.00')),
            Decimal('0.00'),
        )

    def __str__(self):
        return f"Pedido {self.id}"


class PedidoItem(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name='items')
    # PROTECT: borrar un producto/talle no puede borrar ítems de pedidos ya hechos
    variante = models.ForeignKey(Variante, on_delete=models.PROTECT)
    color_nombre = models.CharField(max_length=100, blank=True, null=True)
    cantidad = models.PositiveIntegerField()
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2)
    precio_total = models.DecimalField(max_digits=10, decimal_places=2)
    def __str__(self):
        return f"{self.variante.producto.nombre} x {self.cantidad}"


class Pago(models.Model):
    pedido = models.OneToOneField(Pedido, on_delete=models.CASCADE)
    metodo = models.CharField(max_length=50)
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    mercado_pago_payment_id = models.CharField(max_length=80, blank=True, null=True)
    cuotas = models.PositiveIntegerField(default=1)
    # Importes informados por la API de Mercado Pago. Vacío (NULL) = la API no lo informó: desconocido,
    # no cero. Los pagos anteriores a esta versión conservan los valores que se guardaron entonces.
    # Costos del comercio: cargos de fee_details que paga el comercio (comisión, costo de cuotas sin interés)
    retencion_mercado_pago = models.DecimalField(max_digits=10, decimal_places=2, default=0, null=True, blank=True)
    # Lo que acredita Mercado Pago (transaction_details.net_received_amount)
    neto_recibido = models.DecimalField(max_digits=10, decimal_places=2, default=0, null=True, blank=True)
    # Cargos que paga la clienta (por ejemplo el interés de cuotas con interés): no son costo del comercio
    cargos_cliente_mercado_pago = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    # Bruto - costos del comercio - neto: retenciones impositivas u otros descuentos que la API solo
    # refleja en el neto, sin detallarlos
    otros_descuentos_mercado_pago = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    detalle_mercado_pago = models.JSONField(default=dict, blank=True)
    fecha_pago = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Pago Pedido {self.pedido.id}"


ORIGENES_RETENCION = (
    ('al_cobrar', 'Calculada al cobrar'),
    ('recalculada', 'Recalculada después'),
)


class PagoPedido(models.Model):
    METODOS_PAGO = (
        ('efectivo', 'Efectivo'),
        ('mercado_pago', 'Mercado Pago'),
        ('tarjeta', 'Tarjeta/Posnet'),
        ('transferencia', 'Transferencia'),
    )
    pedido = models.ForeignKey(
        Pedido,
        on_delete=models.CASCADE,
        related_name='pagos_registrados'
    )
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    metodo_pago = models.CharField(
        max_length=20,
        choices=METODOS_PAGO,
        default='efectivo'
    )
    observaciones = models.CharField(max_length=255, blank=True)
    fecha = models.DateTimeField(auto_now_add=True)
    # Retención estimada de este cobro con el % de su medio al momento de cobrar.
    # NULL = no calculada (pagos anteriores a esta versión), nunca cero.
    retencion_porcentaje = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    retencion = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    retencion_origen = models.CharField(max_length=20, choices=ORIGENES_RETENCION, null=True, blank=True)

    class Meta:
        ordering = ['-fecha']

    def __str__(self):
        return f"Pago ${self.monto} - Pedido #{self.pedido.id}"

    @property
    def neto(self):
        return self.monto - (self.retencion or Decimal('0.00'))


class Gasto(models.Model):
    descripcion = models.CharField(max_length=200)
    monto = models.DecimalField(max_digits=10, decimal_places=2)
    fecha = models.DateField()
    observaciones = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.descripcion} - ${self.monto}"
ESTADOS_PAGO = [
    ("PAGADO", "Pagado"),
    ("PARCIAL", "Parcial"),
]


class VentaLocalActivaManager(models.Manager):
    """Manager por defecto de VentaLocal: excluye ventas eliminadas lógicamente.
    Las vistas operativas igualmente filtran eliminada=False explícitamente como defensa en profundidad."""
    def get_queryset(self):
        return super().get_queryset().filter(eliminada=False)


class VentaLocal(models.Model):
    METODOS_PAGO = (
        ('efectivo', 'Efectivo'),
        ('mercado_pago', 'Mercado Pago'),
        ('mercado_pago_qr', 'Mercado Pago QR'),
        ('tarjeta', 'Tarjeta'),
        ('transferencia', 'Transferencia'),
    )
    METODOS_ENTREGA = (
        ('local', 'Retiro en local'),
        ('envio', 'Con envio'),
    )

    cliente = models.ForeignKey(
        Cliente,
        on_delete=models.CASCADE,
        related_name='ventas_local'
    )

    total = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    descuento_pago_porcentaje = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    descuento_pago_monto = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    created_at = models.DateTimeField(
        auto_now_add=True
    )

    monto_pagado = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    saldo_pendiente = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )

    estado_pago = models.CharField(
        max_length=20,
        choices=ESTADOS_PAGO,
        default="PAGADO"
    )
    
    metodo_pago = models.CharField(
        max_length=20,
        choices=METODOS_PAGO,
        default='efectivo'
    )

    metodo_entrega = models.CharField(
        max_length=20,
        choices=METODOS_ENTREGA,
        default='local'
    )

    # Envío Flex cobrado en la venta presencial (0 si es retiro en local)
    costo_envio = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    opcion_flex = models.ForeignKey(
        'OpcionEnvioFlex',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ventas_locales',
    )

    direccion = models.ForeignKey(
        'users.Direccion',
        on_delete=models.SET_NULL,
        null=True,
        blank=True
    )
    # Dirección propia de esta venta local (opcionales; si están cargados prevalecen sobre
    # venta.direccion sin modificar nunca el registro general en users.Direccion).
    calle_numero = models.CharField(max_length=255, blank=True, null=True)
    localidad = models.CharField(max_length=100, blank=True, null=True)
    provincia = models.CharField(max_length=50, blank=True, null=True)
    codigo_postal = models.CharField(max_length=10, blank=True, null=True)
    direccion_referencia = models.CharField(max_length=255, blank=True, null=True)

    es_regalo = models.BooleanField(default=False)
    retencion = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0,
        help_text="Monto retenido por pago con tarjeta/MP"
    )

    # Eliminación lógica invisible: desaparece de gestión habitual y estadísticas vigentes
    # conservando pagos, historial y trazabilidad de stock para auditoría.
    eliminada = models.BooleanField(default=False, db_index=True)
    eliminada_en = models.DateTimeField(null=True, blank=True)
    eliminada_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='ventas_locales_eliminadas',
    )
    motivo_eliminacion = models.TextField(blank=True, default='')
    # Marca explícita de si la venta descontó stock y si ya fue restituido (idempotencia)
    stock_descontado = models.BooleanField(default=True)
    stock_restituido = models.BooleanField(default=False)
    operacion_eliminacion_id = models.CharField(
        max_length=40,
        null=True,
        blank=True,
        unique=True,
    )

    objects = VentaLocalActivaManager()
    all_objects = models.Manager()

    class Meta:
        base_manager_name = 'all_objects'

    def __str__(self):

        return f"Venta #{self.id}"

    @property
    def tiene_direccion_propia(self):
        return any(
            (getattr(self, campo) or '').strip()
            for campo in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia')
        )

    @property
    def direccion_efectiva(self):
        """Dirección vigente de esta venta: usa los campos propios si existen y si no hace fallback
        a venta.direccion (compatibilidad con ventas históricas sin modificar users.Direccion)."""
        if self.tiene_direccion_propia:
            return {
                'calle_numero': (self.calle_numero or '').strip(),
                'localidad': (self.localidad or '').strip(),
                'provincia': (self.provincia or '').strip(),
                'codigo_postal': (self.codigo_postal or '').strip(),
                'direccion_referencia': (self.direccion_referencia or '').strip(),
                'es_propia': True,
            }
        if self.direccion:
            return {
                'calle_numero': f'{self.direccion.calle} {self.direccion.numero}'.strip(),
                'localidad': (self.direccion.ciudad or '').strip(),
                'provincia': (self.direccion.provincia or '').strip(),
                'codigo_postal': (self.direccion.codigo_postal or '').strip(),
                'direccion_referencia': (self.direccion.referencia or '').strip(),
                'es_propia': False,
            }
        return {
            'calle_numero': '',
            'localidad': '',
            'provincia': '',
            'codigo_postal': '',
            'direccion_referencia': '',
            'es_propia': False,
        }

    @property
    def direccion_texto(self):
        datos = self.direccion_efectiva
        if not any(datos[c] for c in ('calle_numero', 'localidad', 'provincia', 'codigo_postal', 'direccion_referencia')):
            return ''
        partes = [p for p in (datos['calle_numero'], datos['localidad'], datos['provincia']) if p]
        texto = ', '.join(partes)
        if datos['codigo_postal']:
            texto = f'{texto} - CP {datos["codigo_postal"]}' if texto else f'CP {datos["codigo_postal"]}'
        if datos['direccion_referencia']:
            texto = f'{texto} (Ref: {datos["direccion_referencia"]})' if texto else f'Ref: {datos["direccion_referencia"]}'
        if not datos['es_propia'] and self.direccion and self.direccion.etiqueta:
            texto = f'{self.direccion.etiqueta}: {texto}'
        return texto

    @property
    def saldo_a_favor(self):
        return max(
            (self.monto_pagado or Decimal('0.00')) - (self.total or Decimal('0.00')),
            Decimal('0.00'),
        )

    @property
    def cantidad_unidades(self):
        # Suma unidades, no líneas (2 de un producto y 1 de otro son 3); usa los items ya precargados
        return sum(item.cantidad for item in self.items.all())


class VentaLocalItem(models.Model):

    venta = models.ForeignKey(
        VentaLocal,
        on_delete=models.CASCADE,
        related_name='items'
    )

    # PROTECT: borrar un producto/talle no puede borrar ítems de ventas ya hechas
    producto = models.ForeignKey(
        Producto,
        on_delete=models.PROTECT
    )

    variante = models.ForeignKey(
        Variante,
        on_delete=models.PROTECT
    )

    color = models.CharField(
        max_length=100
    )

    cantidad = models.PositiveIntegerField()

    precio_unitario = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    subtotal = models.DecimalField(
        max_digits=10,
        decimal_places=2
    )

    def __str__(self):

        return f"{self.producto.nombre} x{self.cantidad}"
class PagoVentaLocal(models.Model):
    ESTADOS_CONCILIACION = (
        ('vigente', 'Vigente'),
        ('pendiente_reintegro', 'Pendiente de reintegro'),
        ('reintegrado', 'Reintegrado manualmente'),
        ('acreditado', 'Resuelto con crédito'),
    )

    venta = models.ForeignKey(
        VentaLocal,
        on_delete=models.CASCADE,
        related_name="pagos"
    )

    monto = models.DecimalField(max_digits=10, decimal_places=2)

    fecha = models.DateTimeField(auto_now_add=True)

    # Medio y retención estimada de cada cobro (vacíos en los cobros anteriores a esta versión)
    metodo_pago = models.CharField(max_length=20, choices=VentaLocal.METODOS_PAGO, null=True, blank=True)
    retencion = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    retencion_porcentaje = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    retencion_origen = models.CharField(max_length=20, choices=ORIGENES_RETENCION, null=True, blank=True)
    # Conciliación separada cuando la venta local asociada fue eliminada: el cobro nunca se borra.
    estado_conciliacion = models.CharField(
        max_length=25,
        choices=ESTADOS_CONCILIACION,
        default='vigente',
        db_index=True,
    )
    observacion_conciliacion = models.TextField(blank=True, default='')


class ConfiguracionEnvio(models.Model):
    # Envío Flex con precio
    flex_activo = models.BooleanField(
        default=True,
        help_text='Mostrar Envío Flex (con precio) en el checkout'
    )
    precio_flex = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        default=0
    )
    zonas_flex = models.TextField(
        blank=True,
        help_text='Zonas para Envío Flex con precio. Separar con coma.'
    )

    # Envío Flex Gratis
    flex_gratis_activo = models.BooleanField(
        default=False,
        help_text='Mostrar Envío Flex Gratis en el checkout'
    )
    zonas_flex_gratis = models.TextField(
        blank=True,
        help_text='Zonas para Envío Flex Gratis. Separar con coma.'
    )

    # Correo Argentino (precio automático via API)
    correo_activo = models.BooleanField(
        default=False,
        help_text='Mostrar Correo Argentino en el checkout (precio automático)'
    )

    # Campos legacy (mantener por compatibilidad, no se usan)
    flex_gratis = models.BooleanField(default=False)
    correo_gratis = models.BooleanField(default=False)
    correo_a_coordinar = models.BooleanField(default=False)
    precio_correo = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self):
        return "Configuracion de Envios"

    @classmethod
    def actual(cls):
        configuracion, _ = cls.objects.get_or_create(pk=1)
        return configuracion

    @property
    def costo_flex(self):
        return self.precio_flex

    @property
    def zonas_flex_lista(self):
        return [
            zona.strip()
            for zona in self.zonas_flex.split(',')
            if zona.strip()
        ]

    @property
    def zonas_flex_gratis_lista(self):
        return [
            zona.strip()
            for zona in self.zonas_flex_gratis.split(',')
            if zona.strip()
        ]


class ConfiguracionPaquete(models.Model):
    """Peso y medidas del paquete ya embalado para cada tamaño (chico, mediano, grande). Cada producto
    solo elige su tamaño (Producto.tamano_paquete) y con estos datos se cotiza Correo Argentino.
    Gramos y centímetros enteros: es lo que espera MiCorreo en "dimensions".
    Compatible con PostgreSQL y MySQL: solo campos estándar y un índice único; la regla "mayor que 0"
    la valida el admin (MinValueValidator) y el cálculo del envío no usa valores en 0."""
    # Clave primaria explícita: no depende de DEFAULT_AUTO_FIELD (que cambia según la versión de
    # Django) y así no genera migraciones de "alter id"
    id = models.AutoField(primary_key=True)
    tamano = models.CharField(
        'Tamaño',
        max_length=20,
        choices=Producto.TAMANOS_PAQUETE,
        unique=True,
        error_messages={'unique': 'Ya existe una configuración para ese tamaño de paquete.'},
    )
    peso_gramos = models.PositiveIntegerField(
        'Peso embalado (g)',
        validators=[MinValueValidator(1, message='El peso tiene que ser mayor que 0.')],
        help_text='Peso total del paquete ya embalado, en gramos.',
    )
    alto_cm = models.PositiveIntegerField(
        'Alto (cm)',
        validators=[MinValueValidator(1, message='El alto tiene que ser mayor que 0.')],
    )
    ancho_cm = models.PositiveIntegerField(
        'Ancho (cm)',
        validators=[MinValueValidator(1, message='El ancho tiene que ser mayor que 0.')],
    )
    largo_cm = models.PositiveIntegerField(
        'Largo (cm)',
        validators=[MinValueValidator(1, message='El largo tiene que ser mayor que 0.')],
    )

    class Meta:
        verbose_name = 'Paquete de envío'
        verbose_name_plural = 'Paquetes de envío'
        ordering = ['id']

    def __str__(self):
        return (
            f'{self.get_tamano_display()}: {self.peso_gramos} g, '
            f'{self.alto_cm} x {self.ancho_cm} x {self.largo_cm} cm'
        )


class OpcionEnvioFlex(models.Model):
    nombre = models.CharField(max_length=100, unique=True)
    activo = models.BooleanField(default=True)
    es_gratis = models.BooleanField(default=False)
    precio = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    zonas = models.TextField(
        blank=True,
        help_text='Separar zonas con coma. Ej: CABA, La Plata, Quilmes'
    )
    orden = models.PositiveIntegerField(default=0, help_text='Para ordenar en checkout')

    class Meta:
        ordering = ['orden', 'nombre']
        verbose_name = 'Opción de Envío Flex'
        verbose_name_plural = 'Opciones de Envío Flex'

    def __str__(self):
        return self.nombre

    def save(self, *args, **kwargs):
        # Capitalizar nombre y zonas automáticamente
        if self.nombre:
            self.nombre = capitalizar_texto(self.nombre)
        if self.zonas:
            self.zonas = ', '.join([capitalizar_texto(z) for z in self.zonas.split(',') if z.strip()])
        super().save(*args, **kwargs)

    @property
    def costo_actual(self):
        from decimal import Decimal
        return Decimal('0') if self.es_gratis else self.precio

    @property
    def zonas_lista(self):
        return [capitalizar_texto(z) for z in self.zonas.split(',') if z.strip()]

    @property
    def texto_costo(self):
        if self.es_gratis:
            return 'Gratis'
        return f'${self.precio:,.0f}'.replace(',', '.')

    def incluye_direccion(self, direccion):
        if not direccion:
            return False
        if not self.zonas_lista:
            # Sin zonas cargadas la opción se muestra como "Zonas a confirmar": acepta cualquier dirección
            return True
        import unicodedata
        def normalizar(valor):
            texto = unicodedata.normalize('NFKD', str(valor or ''))
            texto = ''.join(c for c in texto if not unicodedata.combining(c))
            return ' '.join(texto.casefold().split())
        ubicacion = normalizar(f'{direccion.ciudad} {direccion.provincia} {direccion.codigo_postal}')
        return any(normalizar(zona) in ubicacion for zona in self.zonas_lista)


class EnvioPedido(models.Model):
    PROVEEDORES = (
        ('correo_argentino', 'Correo Argentino'),
        ('flex', 'Envio Flex'),
    )
    TIPOS_ENTREGA = (
        ('domicilio', 'A domicilio'),
        ('sucursal', 'Retiro en sucursal'),
    )
    ESTADOS = (
        ('pendiente', 'Pendiente de generar etiqueta'),
        ('etiqueta_generada', 'Etiqueta generada'),
        ('despachado', 'Despachado'),
        ('en_transito', 'En transito'),
        ('entregado', 'Entregado'),
        ('error', 'Error al generar envio'),
    )

    pedido = models.OneToOneField(
        Pedido,
        on_delete=models.CASCADE,
        related_name='envio'
    )
    proveedor = models.CharField(max_length=30, choices=PROVEEDORES)
    tipo_entrega = models.CharField(max_length=20, choices=TIPOS_ENTREGA, default='domicilio')
    estado = models.CharField(max_length=30, choices=ESTADOS, default='pendiente')
    costo = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tracking = models.CharField(max_length=120, blank=True, null=True)
    sucursal = models.CharField(max_length=255, blank=True, null=True)
    sucursal_id = models.CharField(max_length=50, blank=True, null=True, help_text='ID de sucursal para PAQ.AR')
    etiqueta = models.FileField(upload_to='etiquetas_envio/', blank=True, null=True)
    respuesta_api = models.JSONField(default=dict, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"Envio Pedido {self.pedido_id} - {self.get_proveedor_display()}"


class ConfiguracionPago(models.Model):
    descuento_transferencia_porcentaje = models.DecimalField(
        'Descuento por transferencia (%)', max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    descuento_efectivo_porcentaje = models.DecimalField(
        'Descuento por efectivo (%)', max_digits=5, decimal_places=2, default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)],
    )
    mercado_pago_activo = models.BooleanField(default=True)
    transferencia_activa = models.BooleanField(default=True)
    titular_cuenta = models.CharField(max_length=150, default='Yazmin Miranda Capitanio')
    cuit_cuil = models.CharField(max_length=30, default='27-39554727-0')
    cvu = models.CharField(max_length=60, default='0000003100042870767609')
    alias = models.CharField(max_length=80, default='indiragold.')
    texto_mercado_pago = models.CharField(
        max_length=255,
        default='Podes pagar con dinero en cuenta, tarjeta de debito o credito desde Mercado Pago.'
    )
    texto_transferencia = models.CharField(
        max_length=255,
        default='Transferi el monto exacto y envianos el comprobante por WhatsApp.'
    )
    retencion_tarjeta_porcentaje = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        help_text="Porcentaje de retención para pagos con tarjeta/posnet"
    )
    retencion_mercado_pago_presencial_porcentaje = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=0,
        help_text="Porcentaje de retención para ventas del local cobradas con Mercado Pago"
    )

    def __str__(self):
        return "Configuracion de Pagos"

    @classmethod
    def actual(cls):
        configuracion, _ = cls.objects.get_or_create(pk=1)
        return configuracion


class PlanCuotasMercadoPago(models.Model):
    configuracion = models.ForeignKey(
        ConfiguracionPago,
        on_delete=models.CASCADE,
        related_name='planes_cuotas'
    )
    cuotas = models.PositiveIntegerField()
    sin_interes = models.BooleanField(default=True)
    retencion_porcentaje = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    activo = models.BooleanField(default=True)
    orden = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['orden', 'cuotas']

    def __str__(self):
        tipo = "sin interes" if self.sin_interes else "con interes"
        return f"Hasta {self.cuotas} cuotas {tipo}"


class Cambio(models.Model):
    pedido = models.ForeignKey(
        'Pedido',
        on_delete=models.CASCADE,
        related_name='cambios',
        null=True,
        blank=True
    )
    venta_local = models.ForeignKey(
        'VentaLocal',
        on_delete=models.CASCADE,
        related_name='cambios',
        null=True,
        blank=True
    )

    producto_devuelto = models.ForeignKey(
        Producto,
        on_delete=models.SET_NULL,
        null=True,
        related_name='cambios_devueltos',
        verbose_name='Producto devuelto'
    )
    variante_devuelta = models.ForeignKey(
        Variante,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cambios_devueltos',
        verbose_name='Variante devuelta'
    )
    cantidad_devuelta = models.PositiveIntegerField(default=1)

    producto_entregado = models.ForeignKey(
        Producto,
        on_delete=models.SET_NULL,
        null=True,
        related_name='cambios_entregados',
        verbose_name='Producto entregado'
    )
    variante_entregada = models.ForeignKey(
        Variante,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cambios_entregados',
        verbose_name='Variante entregada'
    )
    cantidad_entregada = models.PositiveIntegerField(default=1)
    # Colores del ítem devuelto y del entregado: para mover el stock por color si después se cancela
    color_devuelto = models.CharField(max_length=100, blank=True, default='')
    color_entregado = models.CharField(max_length=100, blank=True, default='')

    motivo = models.TextField(blank=True)
    fecha = models.DateTimeField(auto_now_add=True)

    # Importes del cambio (los guardan los cambios de ventas presenciales; vacíos en los anteriores):
    # precio unitario de lo devuelto (lo pagado) y de lo entregado (vigente al cambiar), y la
    # diferencia total (positiva: a cobrar; negativa: nota de crédito a favor del cliente)
    precio_devuelto = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    precio_entregado = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    diferencia = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    registrado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='cambios_registrados',
    )
    # Identifica el envío del formulario: un doble clic o un reenvío no registra el cambio dos veces
    operacion_id = models.CharField(max_length=40, null=True, blank=True, unique=True)

    class Meta:
        verbose_name = 'Cambio'
        verbose_name_plural = 'Cambios'

    def __str__(self):
        return f"Cambio #{self.pk} - {self.fecha.strftime('%d/%m/%Y')}"


class CambioLinea(models.Model):
    """Una prenda de un cambio de venta presencial: algo que devuelve el cliente o algo que se lleva.
    Los cambios de ventas presenciales guardan acá todas sus prendas (pueden ser varias de cada lado)
    y dejan vacíos los campos de producto del Cambio, que usan los cambios online y los anteriores."""
    LADOS = (
        ('devuelto', 'Devuelto'),
        ('entregado', 'Entregado'),
    )

    cambio = models.ForeignKey(Cambio, on_delete=models.CASCADE, related_name='lineas')
    lado = models.CharField(max_length=10, choices=LADOS)
    producto = models.ForeignKey(Producto, on_delete=models.SET_NULL, null=True, related_name='+')
    variante = models.ForeignKey(Variante, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    color = models.CharField(max_length=100, blank=True, default='')
    cantidad = models.PositiveIntegerField()
    # Precio unitario de lista (lo devuelto: el de la venta; lo entregado: el vigente al cambiar) y el
    # que se usó en el cambio, con el descuento del medio de pago de la venta original
    precio_lista = models.DecimalField(max_digits=10, decimal_places=2)
    precio_unitario = models.DecimalField(max_digits=10, decimal_places=2)

    class Meta:
        verbose_name = 'Prenda del cambio'
        verbose_name_plural = 'Prendas del cambio'
        ordering = ['id']

    def __str__(self):
        return f'{self.get_lado_display()}: {self.cantidad} × {self.producto or "Producto eliminado"}'


class NotaCredito(models.Model):
    ESTADO_CHOICES = [
        ('vigente', 'Vigente'),
        ('usada', 'Usada'),
        ('vencida', 'Vencida'),
        ('anulada', 'Anulada'),
    ]

    pedido = models.ForeignKey(
        'Pedido',
        on_delete=models.CASCADE,
        related_name='notas_credito',
        null=True,
        blank=True,
        verbose_name='Pedido de origen'
    )
    venta_local = models.ForeignKey(
        'VentaLocal',
        on_delete=models.CASCADE,
        related_name='notas_credito',
        null=True,
        blank=True,
        verbose_name='Venta local de origen'
    )

    monto = models.DecimalField(max_digits=12, decimal_places=2)
    motivo = models.TextField(blank=True)
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='vigente')

    pedido_uso = models.ForeignKey(
        'Pedido',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='notas_credito_usadas',
        verbose_name='Pedido donde se usó'
    )
    fecha_uso = models.DateTimeField(null=True, blank=True)

    fecha_creacion = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Nota de Crédito'
        verbose_name_plural = 'Notas de Crédito'

    def __str__(self):
        return f"NC #{self.pk} - ${self.monto} ({self.estado})"


class NotaCreditoItem(models.Model):
    """Unidades de un ítem del pedido devueltas con una nota de crédito (vuelven al stock)."""
    nota_credito = models.ForeignKey(NotaCredito, on_delete=models.CASCADE, related_name='items')
    pedido_item = models.ForeignKey('PedidoItem', on_delete=models.PROTECT, related_name='devoluciones')
    cantidad = models.PositiveIntegerField()

    def __str__(self):
        return f"{self.pedido_item} x {self.cantidad} (NC #{self.nota_credito_id})"


class HistorialModificacionVenta(models.Model):
    """Registro inmutable (append-only) de modificaciones en pedidos web y ventas locales,
    así como de eliminaciones lógicas de ventas locales y su restitución de stock."""

    TIPOS_OPERACION = (
        ('modificacion_pedido', 'Modificación de pedido web'),
        ('modificacion_venta_local', 'Modificación de venta local'),
        ('eliminacion_venta_local', 'Eliminación de venta local'),
    )

    tipo_operacion = models.CharField(max_length=30, choices=TIPOS_OPERACION, db_index=True)
    pedido = models.ForeignKey(
        'Pedido',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='historial_modificaciones',
    )
    venta_local = models.ForeignKey(
        'VentaLocal',
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name='historial_modificaciones',
    )
    # Identificador de operación para garantizar idempotencia ante reenvíos/doble clic.
    operacion_id = models.CharField(max_length=40, unique=True)
    usuario = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='modificaciones_ventas',
    )
    fecha = models.DateTimeField(auto_now_add=True, db_index=True)
    motivo = models.TextField()

    total_anterior = models.DecimalField(max_digits=12, decimal_places=2)
    total_nuevo = models.DecimalField(max_digits=12, decimal_places=2)
    diferencia_economica = models.DecimalField(max_digits=12, decimal_places=2)
    costo_envio_anterior = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    costo_envio_nuevo = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    monto_pagado_al_momento = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    saldo_pendiente_nuevo = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))
    saldo_a_favor_nuevo = models.DecimalField(max_digits=12, decimal_places=2, default=Decimal('0.00'))

    datos_anteriores = models.JSONField(default=dict, blank=True)
    datos_nuevos = models.JSONField(default=dict, blank=True)
    movimientos_stock = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ['-fecha', '-id']
        verbose_name = 'Historial de modificación de venta'
        verbose_name_plural = 'Historial de modificaciones de ventas'

    def __str__(self):
        referencia = f'Pedido #{self.pedido_id}' if self.pedido_id else f'Venta local #{self.venta_local_id}'
        return f'{self.get_tipo_operacion_display()} · {referencia} ({self.fecha:%d/%m/%Y %H:%M})'

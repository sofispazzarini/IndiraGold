"""Eliminar productos: con ventas se archivan (sin fotos, fuera del panel) y el historial y las
estadísticas no cambian; sin ventas se borran del todo. En ambos casos se borran las fotos."""
import shutil
import tempfile
from io import BytesIO

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from carritos.models import CarritoItem
from pedidos.models import PedidoItem, VentaLocal, VentaLocalItem
from pedidos.tests import DatosStockMixin
from productos.imagenes import TAMANOS, nombre_derivada
from productos.models import CategoriaOrden, CategoriaOrdenProducto, ImagenProducto, Oferta, Producto, Subcategoria

MEDIA_TEMPORAL = tempfile.mkdtemp()


def foto_png():
    salida = BytesIO()
    Image.new('RGB', (20, 20), 'red').save(salida, 'PNG')
    return ContentFile(salida.getvalue(), name='foto.png')


@override_settings(MEDIA_ROOT=MEDIA_TEMPORAL)
class EliminarProductoTests(DatosStockMixin, TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA_TEMPORAL, ignore_errors=True)

    def setUp(self):
        self.crear_datos()
        self.subcategoria = Subcategoria.objects.create(nombre='Remeras', categoria=self.categoria, activa=True)
        Producto.objects.filter(pk__in=[self.remera.pk, self.bota.pk]).update(subcategoria=self.subcategoria)
        self.admin_client = self.admin_logueado()

    def agregar_foto(self, producto):
        foto = ImagenProducto.objects.create(producto=producto, imagen=foto_png(), es_portada=True)
        nombres = [foto.imagen.name] + [nombre_derivada(foto.imagen, lado) for lado in TAMANOS]
        for nombre in nombres:
            self.assertTrue(default_storage.exists(nombre), nombre)
        return nombres

    def vender(self):
        """Un pedido aceptado con la remera y una venta presencial de la remera."""
        self.crear_pedido(self.cliente_a, [(self.remera_m, 2, None)], estado='aceptado')
        venta = VentaLocal.objects.create(cliente=self.cliente_b, total=1000, monto_pagado=1000, metodo_pago='efectivo')
        VentaLocalItem.objects.create(
            venta=venta, producto=self.remera, variante=self.remera_l, color='', cantidad=1,
            precio_unitario=1000, subtotal=1000,
        )

    def estadisticas(self):
        contexto = self.admin_client.get(reverse('pedidos:estadisticas_ventas'), {'tipo_periodo': 'hoy'}).context
        return contexto['total_vendido'], contexto['productos_top']

    def eliminar(self, producto):
        with self.captureOnCommitCallbacks(execute=True):
            return self.admin_client.post(reverse('productos:eliminar_producto', args=[producto.pk]))

    def test_con_ventas_se_archiva_sin_tocar_historial_ni_estadisticas(self):
        self.vender()
        archivos = self.agregar_foto(self.remera)
        self.llenar_carrito(self.cliente_a, [(self.remera_m, 1, None)])
        orden = CategoriaOrden.objects.create(nombre='Destacados')
        CategoriaOrdenProducto.objects.create(categoria_orden=orden, producto=self.remera)
        oferta = Oferta.objects.create(nombre='Promo', descuento=10)
        oferta.productos.add(self.remera)
        antes = self.estadisticas()

        self.eliminar(self.remera)

        self.remera.refresh_from_db()
        self.assertTrue(self.remera.archivado)
        self.assertFalse(self.remera.activo)
        self.assertIsNotNone(self.remera.archivado_en)
        self.assertFalse(ImagenProducto.objects.filter(producto=self.remera).exists())
        for nombre in archivos:
            self.assertFalse(default_storage.exists(nombre), nombre)
        self.assertFalse(CarritoItem.objects.filter(variante__producto=self.remera).exists())
        self.assertFalse(CategoriaOrdenProducto.objects.filter(producto=self.remera).exists())
        self.assertFalse(oferta.productos.filter(pk=self.remera.pk).exists())
        self.assertEqual(PedidoItem.objects.filter(variante__producto=self.remera).count(), 1)
        self.assertEqual(VentaLocalItem.objects.filter(producto=self.remera).count(), 1)
        self.assertEqual(self.estadisticas(), antes)
        self.assertEqual(antes[1][0]['variante__producto__nombre'], 'Remera')
        self.assertEqual(antes[1][0]['cantidad_total'], 3)

    def test_sin_ventas_se_borra_con_sus_fotos(self):
        archivos = self.agregar_foto(self.bota)

        self.eliminar(self.bota)

        self.assertFalse(Producto.objects.filter(pk=self.bota.pk).exists())
        for nombre in archivos:
            self.assertFalse(default_storage.exists(nombre), nombre)

    def test_archivado_no_aparece_en_panel_tienda_ni_buscador(self):
        self.vender()
        self.eliminar(self.remera)

        panel = self.admin_client.get(reverse('productos:productos_por_subcategoria', args=[self.subcategoria.pk]))
        self.assertNotIn(self.remera, list(panel.context['productos']))
        self.assertIn(self.bota, list(panel.context['productos']))
        self.assertEqual(self.client.get(reverse('productos:detalle_producto', args=[self.remera.pk])).status_code, 404)
        self.assertEqual(self.admin_client.get(reverse('productos:editar_producto', args=[self.remera.pk])).status_code, 404)
        buscador = self.admin_client.get(reverse('productos:buscar_productos'), {'q': 'Remera'})
        self.assertEqual(buscador.json(), [])
        # Eliminarlo de nuevo no hace nada (ya no está)
        self.assertEqual(self.eliminar(self.remera).status_code, 404)

    def test_eliminar_foto_de_galeria_borra_el_archivo(self):
        archivos = self.agregar_foto(self.bota)
        foto = ImagenProducto.objects.get(producto=self.bota)
        with self.captureOnCommitCallbacks(execute=True):
            self.admin_client.post(reverse('productos:eliminar_foto', args=[foto.pk]))
        for nombre in archivos:
            self.assertFalse(default_storage.exists(nombre), nombre)

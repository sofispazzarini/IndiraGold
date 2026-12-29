"""
Pruebas integrales de gestión de ventas locales (VentaLocal) y pedidos web (Pedido):
- Modificación controlada de VentaLocal y Pedido (ítems, variantes, colores, cantidades, precios históricos).
- Ajuste atómico de stock (deltas, swaps, stock insuficiente, protección NC/Cambio).
- Recálculo de envío en pedidos web (Flex y Correo Argentino, sube/baja/igual/error sin inventar costos).
- Diferencias económicas, pagos completos/parciales/múltiples y pagos de Mercado Pago intactos.
- Eliminación lógica exclusiva de VentaLocal con restitución exacta de stock, idempotencia,
  rollback completo ante error, bloqueo de casos históricos ambiguos y conciliación de pagos.
- Prohibición de eliminación de Pedido web (vistas y Django Admin).
- Impacto exacto en estadísticas, deudas, historial y dashboard admin.

Nota de entorno: estas pruebas corren en SQLite en memoria. Validan reglas de negocio,
atomicidad/rollback, idempotencia por operacion_id y filtros. Los bloqueos concurrentes reales
de filas (SELECT ... FOR UPDATE bajo REPEATABLE READ) requieren verificación en MySQL InnoDB.
"""
from decimal import Decimal
import json
from unittest import mock
import uuid

from django.contrib.admin.sites import AdminSite
from django.contrib.auth.models import User
from django.db import DatabaseError
from django.test import Client, RequestFactory, TestCase
from django.urls import reverse

from pedidos.admin import PedidoAdmin, PedidoItemAdmin, VentaLocalAdmin
from pedidos.models import (
    Cambio,
    CambioLinea,
    ConfiguracionEnvio,
    ConfiguracionPago,
    ConfiguracionPaquete,
    EnvioPedido,
    HistorialModificacionVenta,
    NotaCredito,
    NotaCreditoItem,
    OpcionEnvioFlex,
    Pago,
    PagoPedido,
    PagoVentaLocal,
    Pedido,
    PedidoItem,
    VentaLocal,
    VentaLocalItem,
)
from pedidos.servicios_envio import ErrorEnvio
from productos.models import (
    Categoria,
    Color,
    Oferta,
    Producto,
    Proveedor,
    Talle,
    Variante,
    VarianteColor,
)
from users.models import Cliente, Direccion


class BaseGestionVentasTestCase(TestCase):
    def setUp(self):
        self.admin_user = User.objects.create_superuser(
            username='admin_ventas', email='admin@indiragold.test', password='PasswordSeguro123!'
        )
        self.clienta_user = User.objects.create_user(
            username='30111222',
            email='clienta@indiragold.test',
            password='PasswordSeguro123!',
            first_name='Sofía',
            last_name='Gómez',
        )
        self.cliente = Cliente.objects.create(
            user=self.clienta_user, telefono='2215551234', dni='30111222', deuda_total=Decimal('0.00')
        )
        self.direccion = Direccion.objects.create(
            cliente=self.cliente,
            etiqueta='Casa',
            calle='Calle 7',
            numero='1234',
            ciudad='La Plata',
            provincia='Buenos Aires',
            codigo_postal='1900',
        )

        self.categoria = Categoria.objects.create(nombre='Indumentaria')
        self.proveedor = Proveedor.objects.create(nombre='Proveedor Demo', telefono='2210000000')
        self.talle_s = Talle.objects.create(nombre='S')
        self.talle_m = Talle.objects.create(nombre='M')
        self.talle_l = Talle.objects.create(nombre='L')
        self.color_negro = Color.objects.create(nombre='Negro', codigo_hex='#111111')
        self.color_blanco = Color.objects.create(nombre='Blanco', codigo_hex='#FFFFFF')

        # Producto 1: con stock por color (VarianteColor)
        self.prod_remera = Producto.objects.create(
            codigo='REM-001',
            nombre='Remera Básica',
            tipo='Remera',
            tela='Algodón',
            precio=Decimal('10000.00'),
            stock=10,
            categoria=self.categoria,
            proveedor=self.proveedor,
            tamano_paquete='chico',
        )
        self.var_remera_m = Variante.objects.create(
            producto=self.prod_remera, talle=self.talle_m, stock=10, precio=Decimal('10000.00')
        )
        self.var_remera_m.colores.add(self.color_negro, self.color_blanco)
        self.vc_remera_m_negro = VarianteColor.objects.create(
            variante=self.var_remera_m, color=self.color_negro, stock=5, activo=True
        )
        self.vc_remera_m_blanco = VarianteColor.objects.create(
            variante=self.var_remera_m, color=self.color_blanco, stock=5, activo=True
        )

        self.var_remera_l = Variante.objects.create(
            producto=self.prod_remera, talle=self.talle_l, stock=4, precio=Decimal('12000.00')
        )
        self.var_remera_l.colores.add(self.color_negro)
        self.vc_remera_l_negro = VarianteColor.objects.create(
            variante=self.var_remera_l, color=self.color_negro, stock=4, activo=True
        )

        # Producto 2: sin stock por color (solo Variante.stock)
        self.prod_jean = Producto.objects.create(
            codigo='JEA-001',
            nombre='Jean Clásico',
            tipo='Pantalón',
            tela='Denim',
            precio=Decimal('25000.00'),
            stock=6,
            categoria=self.categoria,
            proveedor=self.proveedor,
            tamano_paquete='mediano',
        )
        self.var_jean_m = Variante.objects.create(
            producto=self.prod_jean, talle=self.talle_m, stock=6, precio=Decimal('25000.00')
        )

        # Producto 3 ajeno (para verificar que nunca se toca su stock)
        self.prod_ajeno = Producto.objects.create(
            codigo='AJE-001',
            nombre='Campera Ajena',
            tipo='Campera',
            tela='Gabardina',
            precio=Decimal('50000.00'),
            stock=7,
            categoria=self.categoria,
            proveedor=self.proveedor,
            tamano_paquete='grande',
        )
        self.var_ajena = Variante.objects.create(
            producto=self.prod_ajeno, talle=self.talle_m, stock=7, precio=Decimal('50000.00')
        )

        # Paquetes para Correo Argentino
        ConfiguracionPaquete.objects.update_or_create(
            tamano='chico', defaults={'peso_gramos': 200, 'alto_cm': 5, 'ancho_cm': 20, 'largo_cm': 25}
        )
        ConfiguracionPaquete.objects.update_or_create(
            tamano='mediano', defaults={'peso_gramos': 500, 'alto_cm': 10, 'ancho_cm': 25, 'largo_cm': 30}
        )
        ConfiguracionPaquete.objects.update_or_create(
            tamano='grande', defaults={'peso_gramos': 1200, 'alto_cm': 15, 'ancho_cm': 35, 'largo_cm': 40}
        )

        self.config_pago = ConfiguracionPago.actual()
        self.config_pago.descuento_efectivo_porcentaje = Decimal('10.00')
        self.config_pago.descuento_transferencia_porcentaje = Decimal('10.00')
        self.config_pago.retencion_tarjeta_porcentaje = Decimal('10.00')
        self.config_pago.save()

        self.admin_client = Client()
        self.admin_client.force_login(self.admin_user)
        self.cliente_client = Client()
        self.cliente_client.force_login(self.clienta_user)

    def _crear_venta_local_via_vista(self, productos, metodo_pago='tarjeta', nueva_deuda='0'):
        resp = self.admin_client.post(
            reverse('pedidos:registrar_venta_local'),
            json.dumps({
                'cliente_id': self.clienta_user.id,
                'productos': productos,
                'metodo_pago': metodo_pago,
                'metodo_entrega': 'local',
                'nueva_deuda': str(nueva_deuda),
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        data = resp.json()
        self.assertTrue(data['success'], data)
        return VentaLocal.objects.get(pk=data['venta_id'])

    def _preview_y_confirmar(self, url, payload_preview, motivo='Ajuste solicitado por clienta', extra_confirm=None):
        p1 = self.admin_client.post(url, json.dumps({**payload_preview, 'confirmar': False}), content_type='application/json')
        self.assertEqual(p1.status_code, 200, p1.content)
        d1 = p1.json()
        self.assertTrue(d1['success'], d1)
        confirm_payload = {
            **payload_preview,
            'confirmar': True,
            'operacion_id': d1['operacion_id'],
            'estado_hash': d1['estado_hash'],
            'motivo': motivo,
            **(extra_confirm or {}),
        }
        p2 = self.admin_client.post(url, json.dumps(confirm_payload), content_type='application/json')
        return d1, p2


class ModificacionVentaLocalTests(BaseGestionVentasTestCase):
    def test_modificar_venta_local_items_cantidades_stock_precio_historico_y_historial(self):
        # Crear venta en efectivo (10% descuento histórico): 2 Remera M Negro ($10.000 c/u) = $20.000 - 10% = $18.000
        venta = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 2}],
            metodo_pago='efectivo',
            nueva_deuda='0',
        )
        item = venta.items.get()
        self.vc_remera_m_negro.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, 3)

        # Cambia el catálogo y cambia el descuento global: NO deben pisar precios ni descuentos históricos
        self.prod_remera.precio = Decimal('15000.00')
        self.prod_remera.save(update_fields=['precio'])
        self.config_pago.descuento_efectivo_porcentaje = Decimal('50.00')
        self.config_pago.save(update_fields=['descuento_efectivo_porcentaje'])

        # Modificación: subir Remera M Negro de 2 -> 3 (intenta manipular precio_unitario=1, debe ignorarse!)
        # y agregar 1 Jean M ($25.000 vigente)
        url = reverse('pedidos:modificar_venta_local', args=[venta.id])
        preview, resp = self._preview_y_confirmar(
            url,
            {
                'items': [
                    {'item_id': item.id, 'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 3, 'precio_unitario': 1},
                    {'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1},
                ]
            },
            motivo='Agregó un jean y una remera más',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        venta.refresh_from_db()
        self.cliente.refresh_from_db()
        self.vc_remera_m_negro.refresh_from_db()
        self.var_jean_m.refresh_from_db()

        # Subtotal: 3 * $10.000 (histórico!) + 1 * $25.000 = $55.000; 10% histórico => total $49.500
        self.assertEqual(venta.total, Decimal('49500.00'))
        self.assertEqual(venta.descuento_pago_porcentaje, Decimal('10.00'))
        self.assertEqual(venta.descuento_pago_monto, Decimal('5500.00'))
        # Cobrado intacto ($18.000), saldo pendiente = $31.500, estado PARCIAL, deuda_total cliente = $31.500
        self.assertEqual(venta.monto_pagado, Decimal('18000.00'))
        self.assertEqual(venta.saldo_pendiente, Decimal('31500.00'))
        self.assertEqual(venta.estado_pago, 'PARCIAL')
        self.assertEqual(self.cliente.deuda_total, Decimal('31500.00'))
        # PagoVentaLocal original intacto
        self.assertEqual(venta.pagos.count(), 1)
        self.assertEqual(venta.pagos.first().monto, Decimal('18000.00'))
        # Stock descontado exactamente por la diferencia: Remera M Negro 3 -> 2; Jean M 6 -> 5; Ajeno intacto 7
        self.assertEqual(self.vc_remera_m_negro.stock, 2)
        self.assertEqual(self.var_jean_m.stock, 5)
        self.var_ajena.refresh_from_db()
        self.assertEqual(self.var_ajena.stock, 7)
        # Historial inmutable creado
        hist = HistorialModificacionVenta.objects.get(venta_local=venta)
        self.assertEqual(hist.total_anterior, Decimal('18000.00'))
        self.assertEqual(hist.total_nuevo, Decimal('49500.00'))
        self.assertEqual(hist.diferencia_economica, Decimal('31500.00'))
        self.assertEqual(hist.motivo, 'Agregó un jean y una remera más')

        # Segunda modificación: baja cantidad -> genera saldo a favor sin alterar PagoVentaLocal y NO sobrescribe historial
        preview2, resp2 = self._preview_y_confirmar(
            url,
            {'items': [{'item_id': item.id, 'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 1}]},
            motivo='Devolvió prendas antes de retirar',
        )
        self.assertEqual(resp2.status_code, 200, resp2.content)
        venta.refresh_from_db()
        self.cliente.refresh_from_db()
        self.vc_remera_m_negro.refresh_from_db()
        self.var_jean_m.refresh_from_db()
        # 1 * $10.000 - 10% = $9.000; pagado sigue $18.000 => saldo_pendiente=0, saldo_a_favor=$9.000
        self.assertEqual(venta.total, Decimal('9000.00'))
        self.assertEqual(venta.monto_pagado, Decimal('18000.00'))
        self.assertEqual(venta.saldo_pendiente, Decimal('0.00'))
        self.assertEqual(venta.saldo_a_favor, Decimal('9000.00'))
        self.assertEqual(self.cliente.deuda_total, Decimal('0.00'))
        # Stock restituido exactamente: Remera M Negro 2 -> 4; Jean M 5 -> 6
        self.assertEqual(self.vc_remera_m_negro.stock, 4)
        self.assertEqual(self.var_jean_m.stock, 6)
        # Ambos registros de historial se conservan
        self.assertEqual(HistorialModificacionVenta.objects.filter(venta_local=venta).count(), 2)

    def test_modificar_venta_local_cambio_variante_y_stock_insuficiente_revierte_todo(self):
        venta = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 2}],
            metodo_pago='tarjeta',
        )
        item = venta.items.get()
        url = reverse('pedidos:modificar_venta_local', args=[venta.id])

        # Intento con stock insuficiente en Remera L Negro (solo hay 4, pide 10)
        resp_fail = self.admin_client.post(
            url,
            json.dumps({
                'confirmar': False,
                'items': [{'item_id': item.id, 'variante_id': self.var_remera_l.id, 'color': 'Negro', 'cantidad': 10}],
            }),
            content_type='application/json',
        )
        self.assertEqual(resp_fail.status_code, 400)
        self.vc_remera_m_negro.refresh_from_db()
        self.vc_remera_l_negro.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, 3)
        self.assertEqual(self.vc_remera_l_negro.stock, 4)

        # Swap válido: 2 Remera M Negro -> 2 Remera L Negro
        _, resp_ok = self._preview_y_confirmar(
            url,
            {'items': [{'item_id': item.id, 'variante_id': self.var_remera_l.id, 'color': 'Negro', 'cantidad': 2}]},
            motivo='Cambio de talle M a L',
        )
        self.assertEqual(resp_ok.status_code, 200, resp_ok.content)
        self.vc_remera_m_negro.refresh_from_db()
        self.vc_remera_l_negro.refresh_from_db()
        # M Negro recuperó las 2 (3 -> 5) y L Negro descontó 2 (4 -> 2)
        self.assertEqual(self.vc_remera_m_negro.stock, 5)
        self.assertEqual(self.vc_remera_l_negro.stock, 2)

    def test_modificar_venta_local_respeta_unidades_ya_cambiadas(self):
        venta = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 2}],
            metodo_pago='tarjeta',
        )
        item = venta.items.get()
        cambio = Cambio.objects.create(
            venta_local=venta, cantidad_devuelta=1, cantidad_entregada=1, diferencia=Decimal('0.00')
        )
        CambioLinea.objects.create(
            cambio=cambio,
            lado='devuelto',
            producto=self.prod_remera,
            variante=self.var_remera_m,
            color='Negro',
            cantidad=1,
            precio_lista=Decimal('10000.00'),
            precio_unitario=Decimal('10000.00'),
        )
        url = reverse('pedidos:modificar_venta_local', args=[venta.id])
        # Intentar eliminar el ítem cambiado (reemplazándolo por Jean) debe rechazarse
        resp = self.admin_client.post(
            url,
            json.dumps({
                'confirmar': False,
                'items': [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}],
            }),
            content_type='application/json',
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn('ya fueron cambiadas', resp.json()['error'])

    def test_modificar_direccion_propia_venta_local_sin_alterar_cliente_ni_importes_ni_otras_operaciones(self):
        # Venta local 1 con envío (histórica inicialmente: solo tiene FK a self.direccion)
        op_flex = OpcionEnvioFlex.objects.create(
            nombre='Flex La Plata', precio=Decimal('3500.00'), zonas='La Plata, City Bell', activo=True
        )
        venta1 = VentaLocal.objects.create(
            cliente=self.cliente,
            total=Decimal('12150.00'),  # (10000 + 3500) - 10% efectivo = 12150
            descuento_pago_porcentaje=Decimal('10.00'),
            descuento_pago_monto=Decimal('1350.00'),
            monto_pagado=Decimal('10000.00'),
            saldo_pendiente=Decimal('2150.00'),
            estado_pago='PARCIAL',
            metodo_pago='efectivo',
            metodo_entrega='envio',
            costo_envio=Decimal('3500.00'),
            opcion_flex=op_flex,
            direccion=self.direccion,
            stock_descontado=True,
        )
        VentaLocalItem.objects.create(
            venta=venta1, producto=self.prod_remera, variante=self.var_remera_m, color='Negro',
            cantidad=1, precio_unitario=Decimal('10000.00'), subtotal=Decimal('10000.00'),
        )
        pago1 = PagoVentaLocal.objects.create(venta=venta1, monto=Decimal('10000.00'), metodo_pago='efectivo')

        # Venta local 2 histórica y Pedido web del MISMO cliente apuntando a la misma self.direccion
        venta2_historica = VentaLocal.objects.create(
            cliente=self.cliente, total=Decimal('25000.00'), monto_pagado=Decimal('25000.00'),
            metodo_pago='tarjeta', metodo_entrega='envio', costo_envio=Decimal('3500.00'),
            direccion=self.direccion, stock_descontado=True,
        )
        VentaLocalItem.objects.create(
            venta=venta2_historica, producto=self.prod_jean, variante=self.var_jean_m, color='',
            cantidad=1, precio_unitario=Decimal('25000.00'), subtotal=Decimal('25000.00'),
        )
        pedido_otro = Pedido.objects.create(
            cliente=self.cliente, total=Decimal('13500.00'), costo_envio=Decimal('3500.00'),
            metodo_entrega='flex', direccion=self.direccion, calle_numero='Calle 7 1234',
            localidad='La Plata', provincia='Buenos Aires', codigo_postal='1900',
            tipo_venta='online', estado='aceptado',
        )

        # Antes de editar: venta histórica muestra self.direccion en detalle y ticket
        det_antes = self.admin_client.get(reverse('pedidos:detalle_venta_local', args=[venta1.id])).json()
        self.assertIn('Calle 7 1234', det_antes['direccion'])
        self.assertFalse(det_antes['direccion_actual']['es_propia'])
        ticket_antes = self.admin_client.get(reverse('pedidos:ticket_envio_venta_local', args=[venta1.id]))
        self.assertContains(ticket_antes, 'Calle 7')
        self.assertContains(ticket_antes, '1234')

        # Modificar ÚNICAMENTE la dirección de venta1 (sin mandar ni cambiar ítems)
        url = reverse('pedidos:modificar_venta_local', args=[venta1.id])
        nueva_dir = {
            'calle_numero': 'Av. 13 850',
            'localidad': 'City Bell',
            'provincia': 'Buenos Aires',
            'codigo_postal': '1896',
            'direccion_referencia': 'Portón negro',
        }
        prev, resp = self._preview_y_confirmar(
            url,
            {'direccion': nueva_dir},
            motivo='Clienta pidió recibir en la casa de su hermana',
        )
        self.assertEqual(resp.status_code, 200, resp.content)
        self.assertTrue(prev['resumen']['direccion']['direccion_modificada'])

        venta1.refresh_from_db()
        pago1.refresh_from_db()
        self.direccion.refresh_from_db()
        venta2_historica.refresh_from_db()
        pedido_otro.refresh_from_db()

        # 1) Dirección propia guardada en VentaLocal
        self.assertTrue(venta1.tiene_direccion_propia)
        self.assertEqual(venta1.calle_numero, 'Av. 13 850')
        self.assertEqual(venta1.localidad, 'City Bell')
        self.assertEqual(venta1.provincia, 'Buenos Aires')
        self.assertEqual(venta1.codigo_postal, '1896')
        self.assertEqual(venta1.direccion_referencia, 'Portón negro')

        # 2) Costo de envío, total, descuentos, pagos y saldo permanecen EXACTAMENTE iguales
        self.assertEqual(venta1.costo_envio, Decimal('3500.00'))
        self.assertEqual(venta1.total, Decimal('12150.00'))
        self.assertEqual(venta1.descuento_pago_porcentaje, Decimal('10.00'))
        self.assertEqual(venta1.descuento_pago_monto, Decimal('1350.00'))
        self.assertEqual(venta1.monto_pagado, Decimal('10000.00'))
        self.assertEqual(venta1.saldo_pendiente, Decimal('2150.00'))
        self.assertEqual(pago1.monto, Decimal('10000.00'))

        # 3) Dirección general del cliente y otras ventas/pedidos quedan INTACTOS
        self.assertEqual(self.direccion.calle, 'Calle 7')
        self.assertEqual(self.direccion.numero, '1234')
        self.assertEqual(self.direccion.ciudad, 'La Plata')
        self.assertEqual(self.direccion.codigo_postal, '1900')
        self.assertFalse(venta2_historica.tiene_direccion_propia)
        self.assertIn('Calle 7 1234', venta2_historica.direccion_texto)
        self.assertEqual(pedido_otro.calle_numero, 'Calle 7 1234')
        self.assertEqual(pedido_otro.direccion.calle, 'Calle 7')

        # 4) Detalle y ticket de envío muestran la nueva dirección propia de venta1, y venta2 sigue mostrando la histórica
        det_despues = self.admin_client.get(reverse('pedidos:detalle_venta_local', args=[venta1.id])).json()
        self.assertIn('Av. 13 850', det_despues['direccion'])
        self.assertIn('City Bell', det_despues['direccion'])
        self.assertIn('Portón negro', det_despues['direccion'])
        self.assertTrue(det_despues['direccion_actual']['es_propia'])
        ticket_despues = self.admin_client.get(reverse('pedidos:ticket_envio_venta_local', args=[venta1.id]))
        self.assertContains(ticket_despues, 'Av. 13 850')
        self.assertContains(ticket_despues, 'City Bell')
        self.assertContains(ticket_despues, 'Portón negro')
        self.assertNotContains(ticket_despues, 'Calle 7')
        ticket_v2 = self.admin_client.get(reverse('pedidos:ticket_envio_venta_local', args=[venta2_historica.id]))
        self.assertContains(ticket_v2, 'Calle 7')

        # 5) Historial registró dirección anterior y nueva
        hist = HistorialModificacionVenta.objects.get(venta_local=venta1)
        self.assertEqual(hist.datos_anteriores['direccion_envio']['calle_numero'], 'Calle 7 1234')
        self.assertEqual(hist.datos_nuevos['direccion_envio']['calle_numero'], 'Av. 13 850')
        self.assertEqual(hist.datos_nuevos['direccion_envio']['localidad'], 'City Bell')
        self.assertEqual(hist.diferencia_economica, Decimal('0.00'))

        # 6) Venta local con retiro en local: si NO se cambia entrega a 'envio', rechaza dirección suelta;
        # si SÍ se cambia metodo_entrega='envio', permite pasarla a envío, recalcula costo y actualiza tickets
        venta_retiro = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}], metodo_pago='tarjeta'
        )
        url_ret = reverse('pedidos:modificar_venta_local', args=[venta_retiro.id])
        r_ret = self.admin_client.post(
            url_ret,
            json.dumps({'confirmar': False, 'direccion': nueva_dir}),
            content_type='application/json',
        )
        self.assertEqual(r_ret.status_code, 400)
        self.assertIn('Con envío', r_ret.json()['error'])

        # Pasar venta de Retiro en local -> Con envío (La Plata $3.500)
        prev_env, r_a_envio = self._preview_y_confirmar(
            url_ret,
            {'metodo_entrega': 'envio', 'direccion': {'direccion_id': self.direccion.id}},
            motivo='Clienta pidió envío a domicilio en lugar de retirar',
        )
        self.assertEqual(r_a_envio.status_code, 200, r_a_envio.content)
        self.assertEqual(prev_env['resumen']['direccion']['costo_envio_original'], '0.00')
        self.assertEqual(prev_env['resumen']['direccion']['costo_envio_nuevo'], '3500.00')
        venta_retiro.refresh_from_db()
        self.assertEqual(venta_retiro.metodo_entrega, 'envio')
        self.assertEqual(venta_retiro.costo_envio, Decimal('3500.00'))
        self.assertEqual(venta_retiro.total, Decimal('28500.00'))
        self.assertEqual(venta_retiro.saldo_pendiente, Decimal('3500.00'))
        ticket_env_nuevo = self.admin_client.get(reverse('pedidos:ticket_envio_venta_local', args=[venta_retiro.id]))
        self.assertContains(ticket_env_nuevo, 'Calle 7 1234')
        self.assertContains(ticket_env_nuevo, '$3.500')

        # Y volver de Con envío -> Retiro en local ($3.500 -> $0,00) sin motivo (opcional)
        _, r_a_local = self._preview_y_confirmar(
            url_ret,
            {'metodo_entrega': 'local'},
            motivo='',
        )
        self.assertEqual(r_a_local.status_code, 200, r_a_local.content)
        venta_retiro.refresh_from_db()
        self.assertEqual(venta_retiro.metodo_entrega, 'local')
        self.assertEqual(venta_retiro.costo_envio, Decimal('0.00'))
        self.assertEqual(venta_retiro.total, Decimal('25000.00'))
        self.assertEqual(venta_retiro.saldo_pendiente, Decimal('0.00'))

    def test_seleccionar_direccion_registrada_o_nueva_del_cliente_en_venta_local(self):
        dir_trabajo = Direccion.objects.create(
            cliente=self.cliente,
            etiqueta='Trabajo',
            calle='Av. 44',
            numero='900',
            ciudad='La Plata',
            provincia='Buenos Aires',
            codigo_postal='1900',
            referencia='Piso 2',
        )
        otro_user = User.objects.create_user(username='30999888', password='PasswordSeguro123!')
        otro_cliente = Cliente.objects.create(user=otro_user, telefono='2219999999', dni='30999888')
        dir_ajena = Direccion.objects.create(
            cliente=otro_cliente, etiqueta='Ajena', calle='Calle 1', numero='10',
            ciudad='La Plata', provincia='Buenos Aires', codigo_postal='1900',
        )

        venta = VentaLocal.objects.create(
            cliente=self.cliente, total=Decimal('13500.00'), monto_pagado=Decimal('13500.00'),
            metodo_pago='tarjeta', metodo_entrega='envio', costo_envio=Decimal('3500.00'),
            direccion=self.direccion, stock_descontado=True,
        )
        VentaLocalItem.objects.create(
            venta=venta, producto=self.prod_remera, variante=self.var_remera_m, color='Negro',
            cantidad=1, precio_unitario=Decimal('10000.00'), subtotal=Decimal('10000.00'),
        )
        url = reverse('pedidos:modificar_venta_local', args=[venta.id])

        # 1) Dirección de otro cliente debe rechazarse
        r_ajena = self.admin_client.post(
            url,
            json.dumps({'confirmar': False, 'direccion': {'direccion_id': dir_ajena.id}}),
            content_type='application/json',
        )
        self.assertEqual(r_ajena.status_code, 400)
        self.assertIn('no pertenece a la clienta', r_ajena.json()['error'])

        # 2) Seleccionar otra dirección registrada del mismo cliente (Trabajo)
        _, r_ok = self._preview_y_confirmar(
            url,
            {'direccion': {'direccion_id': dir_trabajo.id}},
            motivo='Clienta pidió entrega en su dirección de Trabajo',
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        venta.refresh_from_db()
        self.direccion.refresh_from_db()
        self.assertEqual(venta.direccion_id, dir_trabajo.id)
        self.assertEqual(venta.calle_numero, 'Av. 44 900')
        self.assertEqual(venta.direccion_referencia, 'Piso 2')
        self.assertEqual(venta.costo_envio, Decimal('3500.00'))
        self.assertEqual(venta.total, Decimal('13500.00'))
        # Dirección original del cliente intacta
        self.assertEqual(self.direccion.calle, 'Calle 7')

        # 3) Crear una nueva dirección para la clienta vía /users/ajax/crear-direccion/ y asignarla a la venta
        r_crear = self.admin_client.post(
            reverse('users:crear_direccion_ajax'),
            {
                'cliente_id': self.clienta_user.id,
                'etiqueta': 'Casa Madre',
                'calle': 'Calle 50',
                'numero': '555',
                'ciudad': 'La Plata',
                'provincia': 'Buenos Aires',
                'codigo_postal': '1900',
                'referencia': 'Timbre B',
            },
        )
        self.assertEqual(r_crear.status_code, 200, r_crear.content)
        nueva_dir_id = r_crear.json()['direccion']['id']
        _, r_ok2 = self._preview_y_confirmar(
            url,
            {'direccion': {'direccion_id': nueva_dir_id}},
            motivo='Asignada nueva dirección cargada para la clienta',
        )
        self.assertEqual(r_ok2.status_code, 200, r_ok2.content)
        venta.refresh_from_db()
        self.assertEqual(venta.direccion_id, nueva_dir_id)
        self.assertEqual(venta.calle_numero, 'Calle 50 555')
        self.assertEqual(venta.direccion_referencia, 'Timbre B')

    def test_cambiar_direccion_venta_local_recalcula_envio_y_actualiza_tickets_cambio_y_envio(self):
        op_lp = OpcionEnvioFlex.objects.create(
            nombre='Flex La Plata', precio=Decimal('3500.00'), zonas='La Plata', activo=True
        )
        op_caba = OpcionEnvioFlex.objects.create(
            nombre='Flex CABA', precio=Decimal('6000.00'), zonas='CABA, Capital Federal', activo=True
        )
        dir_caba = Direccion.objects.create(
            cliente=self.cliente,
            etiqueta='Oficina CABA',
            calle='Av. Corrientes',
            numero='1500',
            ciudad='CABA',
            provincia='Capital Federal',
            codigo_postal='1042',
            referencia='Piso 4',
        )
        dir_fuera = Direccion.objects.create(
            cliente=self.cliente,
            etiqueta='Bariloche',
            calle='Mitre',
            numero='200',
            ciudad='Bariloche',
            provincia='Río Negro',
            codigo_postal='8400',
        )

        # Venta con 1 Remera ($10.000) + Flex La Plata ($3.500) = $13.500 en tarjeta (0% desc), pagada completa
        venta = VentaLocal.objects.create(
            cliente=self.cliente,
            total=Decimal('13500.00'),
            monto_pagado=Decimal('13500.00'),
            saldo_pendiente=Decimal('0.00'),
            estado_pago='PAGADO',
            metodo_pago='tarjeta',
            metodo_entrega='envio',
            costo_envio=Decimal('3500.00'),
            opcion_flex=op_lp,
            direccion=self.direccion,
            stock_descontado=True,
        )
        VentaLocalItem.objects.create(
            venta=venta, producto=self.prod_remera, variante=self.var_remera_m, color='Negro',
            cantidad=1, precio_unitario=Decimal('10000.00'), subtotal=Decimal('10000.00'),
        )
        PagoVentaLocal.objects.create(venta=venta, monto=Decimal('13500.00'), metodo_pago='tarjeta')
        url = reverse('pedidos:modificar_venta_local', args=[venta.id])

        # 1) Dirección fuera de todas las zonas Flex -> rechaza sin inventar costo
        r_fuera = self.admin_client.post(
            url,
            json.dumps({'confirmar': False, 'direccion': {'direccion_id': dir_fuera.id}}),
            content_type='application/json',
        )
        self.assertEqual(r_fuera.status_code, 400)
        self.assertIn('zona de envío', r_fuera.json()['error'])

        # 2) Cambiar a dirección de CABA -> recalcula envío $3.500 -> $6.000 (+$2.500)
        prev, r_ok = self._preview_y_confirmar(
            url,
            {'direccion': {'direccion_id': dir_caba.id}},
            motivo='Clienta pidió enviar a su oficina de CABA',
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        self.assertEqual(prev['resumen']['direccion']['costo_envio_original'], '3500.00')
        self.assertEqual(prev['resumen']['direccion']['costo_envio_nuevo'], '6000.00')
        self.assertEqual(prev['resumen']['direccion']['diferencia_envio'], '2500.00')

        venta.refresh_from_db()
        self.cliente.refresh_from_db()
        self.assertEqual(venta.opcion_flex_id, op_caba.id)
        self.assertEqual(venta.costo_envio, Decimal('6000.00'))
        self.assertEqual(venta.total, Decimal('16000.00'))
        self.assertEqual(venta.monto_pagado, Decimal('13500.00'))
        self.assertEqual(venta.saldo_pendiente, Decimal('2500.00'))
        self.assertEqual(venta.estado_pago, 'PARCIAL')
        self.assertEqual(self.cliente.deuda_total, Decimal('2500.00'))

        # Historial guardó costo_envio_anterior y costo_envio_nuevo
        hist = HistorialModificacionVenta.objects.get(venta_local=venta)
        self.assertEqual(hist.costo_envio_anterior, Decimal('3500.00'))
        self.assertEqual(hist.costo_envio_nuevo, Decimal('6000.00'))
        self.assertEqual(hist.diferencia_economica, Decimal('2500.00'))

        # Ambos tickets reflejan el nuevo envío, la nueva dirección y el nuevo total
        ticket_envio = self.admin_client.get(reverse('pedidos:ticket_envio_venta_local', args=[venta.id]))
        self.assertEqual(ticket_envio.status_code, 200)
        self.assertContains(ticket_envio, 'Av. Corrientes 1500')
        self.assertContains(ticket_envio, 'CABA')
        self.assertContains(ticket_envio, '$6.000')
        self.assertNotContains(ticket_envio, '$3.500')

        ticket_cambio = self.admin_client.get(reverse('pedidos:ticket_cambio_venta_local', args=[venta.id]))
        self.assertEqual(ticket_cambio.status_code, 200)
        self.assertContains(ticket_cambio, '$6.000')
        self.assertContains(ticket_cambio, '$16.000')
        self.assertNotContains(ticket_cambio, '$13.500')

        # 3) Volver a La Plata ($6.000 -> $3.500, -$2.500): deuda vuelve a $0
        _, r_vuelta = self._preview_y_confirmar(
            url,
            {'direccion': {'direccion_id': self.direccion.id}},
            motivo='Volvió a elegir La Plata',
        )
        self.assertEqual(r_vuelta.status_code, 200, r_vuelta.content)
        venta.refresh_from_db()
        self.cliente.refresh_from_db()
        self.assertEqual(venta.costo_envio, Decimal('3500.00'))
        self.assertEqual(venta.total, Decimal('13500.00'))
        self.assertEqual(venta.saldo_pendiente, Decimal('0.00'))
        self.assertEqual(venta.estado_pago, 'PAGADO')
        self.assertEqual(self.cliente.deuda_total, Decimal('0.00'))


class EliminacionVentaLocalTests(BaseGestionVentasTestCase):
    def test_eliminar_venta_local_restituye_varios_productos_desaparece_de_todo_y_no_toca_ajenos(self):
        venta = self._crear_venta_local_via_vista(
            [
                {'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 2},
                {'variante_id': self.var_remera_m.id, 'color': 'Blanco', 'cantidad': 1},
                {'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 2},
            ],
            metodo_pago='tarjeta',
            nueva_deuda='30000',
        )
        # Total = 2*10000 + 1*10000 + 2*25000 = $80.000; pagado = $50.000; deuda = $30.000
        self.assertEqual(venta.total, Decimal('80000.00'))
        self.assertEqual(venta.monto_pagado, Decimal('50000.00'))
        self.assertEqual(venta.saldo_pendiente, Decimal('30000.00'))
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.deuda_total, Decimal('30000.00'))

        # Estadísticas ANTES de eliminar
        est_antes = self.admin_client.get(reverse('pedidos:estadisticas_ventas')).context
        self.assertEqual(est_antes['total_vendido'], Decimal('80000.00'))
        self.assertEqual(est_antes['ingresos_brutos'], Decimal('50000.00'))
        self.assertEqual(est_antes['total_deudas'], Decimal('30000.00'))

        url_elim = reverse('pedidos:eliminar_venta_local', args=[venta.id])
        # Preview
        p1 = self.admin_client.post(url_elim, json.dumps({'confirmar': False}), content_type='application/json')
        self.assertEqual(p1.status_code, 200)
        d1 = p1.json()
        self.assertTrue(d1['resumen']['tiene_pagos'])

        # Sin estado_conciliacion debe fallar
        bad1 = self.admin_client.post(
            url_elim,
            json.dumps({
                'confirmar': True,
                'operacion_id': d1['operacion_id'],
                'estado_hash': d1['estado_hash'],
                'motivo': 'Cargada por error',
            }),
            content_type='application/json',
        )
        self.assertEqual(bad1.status_code, 400)

        # Con reintegrado SIN observación debe fallar
        bad2 = self.admin_client.post(
            url_elim,
            json.dumps({
                'confirmar': True,
                'operacion_id': d1['operacion_id'],
                'estado_hash': d1['estado_hash'],
                'motivo': 'Cargada por error',
                'estado_conciliacion': 'reintegrado',
                'observacion_conciliacion': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(bad2.status_code, 400)

        # Confirmar con reintegrado + observación obligatoria
        ok = self.admin_client.post(
            url_elim,
            json.dumps({
                'confirmar': True,
                'operacion_id': d1['operacion_id'],
                'estado_hash': d1['estado_hash'],
                'motivo': 'Cargada dos veces por error',
                'estado_conciliacion': 'reintegrado',
                'observacion_conciliacion': 'Se devolvieron $50.000 por transferencia el 29/12.',
            }),
            content_type='application/json',
        )
        self.assertEqual(ok.status_code, 200, ok.content)

        # Stock restituido exactamente a valores originales; producto ajeno intacto
        self.vc_remera_m_negro.refresh_from_db()
        self.vc_remera_m_blanco.refresh_from_db()
        self.var_jean_m.refresh_from_db()
        self.var_ajena.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, 5)
        self.assertEqual(self.vc_remera_m_blanco.stock, 5)
        self.assertEqual(self.var_jean_m.stock, 6)
        self.assertEqual(self.var_ajena.stock, 7)

        # Deuda del cliente descontada (solo saldo_pendiente=$30.000), PagoVentaLocal conservado intacto
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.deuda_total, Decimal('0.00'))
        pago = PagoVentaLocal.objects.get(venta_id=venta.id)
        self.assertEqual(pago.monto, Decimal('50000.00'))
        self.assertEqual(pago.estado_conciliacion, 'reintegrado')
        self.assertIn('50.000', pago.observacion_conciliacion)

        # Desaparece de TODO lo operativo y no existe pantalla ni enlace de ventas eliminadas
        self.assertFalse(VentaLocal.objects.filter(pk=venta.id).exists())
        self.assertEqual(self.admin_client.get(reverse('pedidos:detalle_venta_local', args=[venta.id])).status_code, 404)
        resp_listado = self.admin_client.get(reverse('pedidos:ventas_presenciales'))
        self.assertEqual(resp_listado.status_code, 200)
        self.assertEqual(len(resp_listado.context['ventas']), 0)
        self.assertNotContains(resp_listado, 'Auditoría y conciliación')
        self.assertNotContains(resp_listado, 'Historial de ventas locales eliminadas')
        self.assertNotContains(resp_listado, 'ventas-presenciales/eliminadas')
        self.assertEqual(len(self.admin_client.get(reverse('pedidos:listado_deudas')).context['deudas']), 0)
        self.assertEqual(len(self.admin_client.get(reverse('pedidos:historial_cliente', args=[self.cliente.id])).context['pedidos']), 0)

        # Estadísticas DESPUÉS de eliminar: $0 en todo
        est_despues = self.admin_client.get(reverse('pedidos:estadisticas_ventas')).context
        self.assertEqual(est_despues['total_vendido'], Decimal('0.00'))
        self.assertEqual(est_despues['ingresos_brutos'], Decimal('0.00'))
        self.assertEqual(est_despues['total_deudas'], Decimal('0.00'))
        self.assertEqual(est_despues['total_retenciones'], Decimal('0.00'))
        self.assertEqual(est_despues['neto_negocio'], Decimal('0.00'))

        # No existe pantalla visible de historial de ventas eliminadas (404)
        self.assertEqual(self.admin_client.get('/pedidos/ventas-presenciales/eliminadas/').status_code, 404)
        self.assertEqual(self.cliente_client.get('/pedidos/ventas-presenciales/eliminadas/').status_code, 404)

        # Reintento con MISMO operacion_id -> idempotente sin doble restitución
        rep1 = self.admin_client.post(
            url_elim,
            json.dumps({
                'confirmar': True,
                'operacion_id': d1['operacion_id'],
                'estado_hash': d1['estado_hash'],
                'motivo': 'Cargada dos veces por error',
                'estado_conciliacion': 'reintegrado',
                'observacion_conciliacion': 'Se devolvieron $50.000.',
            }),
            content_type='application/json',
        )
        self.assertEqual(rep1.status_code, 200)
        self.assertTrue(rep1.json()['duplicado'])

        # Reintento con OTRO operacion_id -> rechazado sin doble restitución
        rep2 = self.admin_client.post(
            url_elim,
            json.dumps({
                'confirmar': True,
                'operacion_id': uuid.uuid4().hex,
                'motivo': 'Segundo intento',
                'estado_conciliacion': 'pendiente_reintegro',
            }),
            content_type='application/json',
        )
        self.assertEqual(rep2.status_code, 400)
        self.vc_remera_m_negro.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, 5)

    def test_error_durante_eliminacion_hace_rollback_completo(self):
        venta = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 2}],
            metodo_pago='efectivo',
            nueva_deuda='18000',
        )
        self.var_jean_m.refresh_from_db()
        self.assertEqual(self.var_jean_m.stock, 4)

        url_elim = reverse('pedidos:eliminar_venta_local', args=[venta.id])
        d1 = self.admin_client.post(url_elim, json.dumps({'confirmar': False}), content_type='application/json').json()

        # Simular error real de BD al crear el registro de historial (después de haber movido stock y marcado eliminada)
        with mock.patch.object(
            HistorialModificacionVenta.objects, 'create', side_effect=DatabaseError('Fallo SQL simulado')
        ):
            resp = self.admin_client.post(
                url_elim,
                json.dumps({
                    'confirmar': True,
                    'operacion_id': d1['operacion_id'],
                    'estado_hash': d1['estado_hash'],
                    'motivo': 'Prueba rollback',
                }),
                content_type='application/json',
            )
        self.assertEqual(resp.status_code, 400)
        # Rollback total: venta sigue activa, stock sigue en 4 y deuda intacta
        venta_bd = VentaLocal.all_objects.get(pk=venta.id)
        self.assertFalse(venta_bd.eliminada)
        self.assertFalse(venta_bd.stock_restituido)
        self.var_jean_m.refresh_from_db()
        self.assertEqual(self.var_jean_m.stock, 4)
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.deuda_total, Decimal('18000.00'))

    def test_bloquea_eliminacion_venta_con_cambio_o_historica_ambigua(self):
        # 1) Venta con Cambio -> bloqueada
        venta_cambio = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}], metodo_pago='tarjeta'
        )
        Cambio.objects.create(venta_local=venta_cambio, cantidad_devuelta=1, cantidad_entregada=1)
        r1 = self.admin_client.post(
            reverse('pedidos:eliminar_venta_local', args=[venta_cambio.id]),
            json.dumps({'confirmar': False}),
            content_type='application/json',
        )
        self.assertEqual(r1.status_code, 400)
        self.assertIn('cambios de prendas', r1.json()['error'])

        # 2) Venta histórica con color hex ambiguo compartido por 2 colores -> bloqueada
        color_gris_a = Color.objects.create(nombre='Gris Claro', codigo_hex='#888888')
        color_gris_b = Color.objects.create(nombre='Gris Oscuro', codigo_hex='#888888')
        var_ambigua = Variante.objects.create(producto=self.prod_remera, talle=self.talle_s, stock=4, precio=Decimal('10000.00'))
        VarianteColor.objects.create(variante=var_ambigua, color=color_gris_a, stock=2, activo=True)
        VarianteColor.objects.create(variante=var_ambigua, color=color_gris_b, stock=2, activo=True)
        venta_ambigua = VentaLocal.objects.create(
            cliente=self.cliente, total=Decimal('10000.00'), monto_pagado=Decimal('10000.00'), stock_descontado=True
        )
        VentaLocalItem.objects.create(
            venta=venta_ambigua, producto=self.prod_remera, variante=var_ambigua, color='#888888',
            cantidad=1, precio_unitario=Decimal('10000.00'), subtotal=Decimal('10000.00')
        )
        r2 = self.admin_client.post(
            reverse('pedidos:eliminar_venta_local', args=[venta_ambigua.id]),
            json.dumps({'confirmar': False}),
            content_type='application/json',
        )
        self.assertEqual(r2.status_code, 400)
        self.assertIn('varios colores', r2.json()['error'])

        # 3) Venta histórica con stock_descontado=False -> bloqueada
        venta_sin_stock = VentaLocal.objects.create(
            cliente=self.cliente, total=Decimal('25000.00'), monto_pagado=Decimal('25000.00'), stock_descontado=False
        )
        VentaLocalItem.objects.create(
            venta=venta_sin_stock, producto=self.prod_jean, variante=self.var_jean_m, color='',
            cantidad=1, precio_unitario=Decimal('25000.00'), subtotal=Decimal('25000.00')
        )
        r3 = self.admin_client.post(
            reverse('pedidos:eliminar_venta_local', args=[venta_sin_stock.id]),
            json.dumps({'confirmar': False}),
            content_type='application/json',
        )
        self.assertEqual(r3.status_code, 400)
        self.assertIn('descontado stock', r3.json()['error'])

        # 4) Venta histórica con NotaCredito vigente -> bloqueada
        venta_nc = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}], metodo_pago='tarjeta'
        )
        NotaCredito.objects.create(venta_local=venta_nc, monto=Decimal('5000.00'), estado='vigente')
        r4 = self.admin_client.post(
            reverse('pedidos:eliminar_venta_local', args=[venta_nc.id]),
            json.dumps({'confirmar': False}),
            content_type='application/json',
        )
        self.assertEqual(r4.status_code, 400)
        self.assertIn('nota de crédito vigente', r4.json()['error'])


class ModificacionPedidoWebYEnvioTests(BaseGestionVentasTestCase):
    def _crear_pedido_web(self, estado='aceptado', metodo_entrega='correo', metodo_pago='mercado_pago',
                          costo_envio=Decimal('4500.00'), con_pago_mp=True, stock_descontado=True,
                          cupon_pct=0, desc_pago_pct=Decimal('0.00')):
        subtotal = Decimal('10000.00')
        desc_cupon = (subtotal * Decimal(cupon_pct) / Decimal('100')).quantize(Decimal('0.01')) if cupon_pct else Decimal('0.00')
        base = (subtotal - desc_cupon) + costo_envio
        desc_pago = (base * desc_pago_pct / Decimal('100')).quantize(Decimal('0.01')) if desc_pago_pct else Decimal('0.00')
        total = base - desc_pago
        pagado = total if con_pago_mp else Decimal('0.00')
        pedido = Pedido.objects.create(
            cliente=self.cliente,
            total=total,
            costo_envio=costo_envio,
            codigo_descuento='PROMO10' if cupon_pct else None,
            descuento_porcentaje=cupon_pct,
            descuento_monto=desc_cupon,
            descuento_pago_porcentaje=desc_pago_pct,
            descuento_pago_monto=desc_pago,
            metodo_entrega=metodo_entrega,
            direccion=self.direccion if metodo_entrega != 'local' else None,
            calle_numero='Calle 7 1234' if metodo_entrega != 'local' else None,
            localidad='La Plata' if metodo_entrega != 'local' else None,
            provincia='Buenos Aires' if metodo_entrega != 'local' else None,
            codigo_postal='1900' if metodo_entrega != 'local' else None,
            correo='correo_argentino' if metodo_entrega == 'correo' else None,
            tipo_correo='domicilio' if metodo_entrega == 'correo' else None,
            tarifa_correo_nombre='Correo Argentino Clásico' if metodo_entrega == 'correo' else None,
            metodo_pago=metodo_pago,
            mercado_pago_referencia=f'pedido_ref_{uuid.uuid4().hex[:8]}' if metodo_pago == 'mercado_pago' else None,
            monto_pagado=pagado,
            deuda=total - pagado,
            tipo_venta='online',
            estado=estado,
            stock_descontado=stock_descontado,
        )
        PedidoItem.objects.create(
            pedido=pedido,
            variante=self.var_remera_m,
            color_nombre='Negro',
            cantidad=1,
            precio_unitario=Decimal('10000.00'),
            precio_total=Decimal('10000.00'),
        )
        if metodo_entrega != 'local':
            EnvioPedido.objects.create(
                pedido=pedido,
                proveedor='correo_argentino' if metodo_entrega == 'correo' else 'flex',
                tipo_entrega='domicilio',
                costo=costo_envio,
            )
        if con_pago_mp:
            Pago.objects.create(
                pedido=pedido,
                metodo='Mercado Pago',
                monto=total,
                mercado_pago_payment_id=f'MP-{uuid.uuid4().hex[:8]}',
                retencion_mercado_pago=Decimal('1000.00'),
                neto_recibido=total - Decimal('1000.00'),
                detalle_mercado_pago={'status': 'approved', 'transaction_amount': float(total)},
            )
        return pedido

    def test_pedido_mp_pagado_modifica_envio_correo_y_preserva_pago_mp_intacto(self):
        pedido = self._crear_pedido_web(estado='aceptado', metodo_entrega='correo', costo_envio=Decimal('4500.00'))
        item = pedido.items.get()
        pago_mp_antes = Pago.objects.get(pedido=pedido)
        url_recalc = reverse('pedidos:recalcular_envio_pedido', args=[pedido.id])
        url_edit = reverse('pedidos:editar_pedido', args=[pedido.id])

        # 1) Recalcular envío con nueva dirección (sube de $4.500 a $6.000 => +$1.500)
        tarifa_sube = [{'codigo': 'CP', 'nombre': 'Correo Argentino Clásico', 'precio': Decimal('6000.00'), 'plazo': '3 a 5 días'}]
        with mock.patch('pedidos.servicios_ventas.cotizar_correo_argentino', return_value=tarifa_sube):
            r_rec = self.admin_client.post(
                url_recalc,
                json.dumps({
                    'envio': {
                        'calle_numero': 'Av. Corrientes 500',
                        'localidad': 'CABA',
                        'provincia': 'Capital Federal',
                        'codigo_postal': '1043',
                        'tipo_correo': 'domicilio',
                        'servicio_correo': 'CP',
                    }
                }),
                content_type='application/json',
            )
        self.assertEqual(r_rec.status_code, 200, r_rec.content)
        d_rec = r_rec.json()
        self.assertEqual(d_rec['costo_original'], '4500.00')
        self.assertEqual(d_rec['costo_nuevo'], '6000.00')
        self.assertEqual(d_rec['diferencia_envio'], '1500.00')

        # 2) Confirmar modificación de dirección y envío
        with mock.patch('pedidos.servicios_ventas.cotizar_correo_argentino', return_value=tarifa_sube):
            _, r_ok = self._preview_y_confirmar(
                url_edit,
                {
                    'items': [{'item_id': item.id, 'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 1}],
                    'envio': {
                        'calle_numero': 'Av. Corrientes 500',
                        'localidad': 'CABA',
                        'provincia': 'Capital Federal',
                        'codigo_postal': '1043',
                        'tipo_correo': 'domicilio',
                        'servicio_correo': 'CP',
                    },
                },
                motivo='Clienta pidió entregar en oficina de CABA',
            )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        pedido.refresh_from_db()
        self.direccion.refresh_from_db()
        pago_mp_despues = Pago.objects.get(pedido=pedido)

        # Total subió $1.500 (de $14.500 a $16.000), deuda = $1.500, monto_pagado intacto
        self.assertEqual(pedido.costo_envio, Decimal('6000.00'))
        self.assertEqual(pedido.total, Decimal('16000.00'))
        self.assertEqual(pedido.monto_pagado, Decimal('14500.00'))
        self.assertEqual(pedido.deuda, Decimal('1500.00'))
        self.assertEqual(pedido.envio.costo, Decimal('6000.00'))
        # NO mutó la dirección maestra de la clienta
        self.assertEqual(self.direccion.codigo_postal, '1900')
        self.assertEqual(self.direccion.ciudad, 'La Plata')
        # Pago MP 100% intacto
        self.assertEqual(pago_mp_despues.monto, pago_mp_antes.monto)
        self.assertEqual(pago_mp_despues.mercado_pago_payment_id, pago_mp_antes.mercado_pago_payment_id)
        self.assertEqual(pago_mp_despues.retencion_mercado_pago, pago_mp_antes.retencion_mercado_pago)

        # Al cobrar la diferencia de $1.500 manualmente, NO sobrescribe pedido.metodo_pago='mercado_pago'
        r_pago = self.admin_client.post(
            reverse('pedidos:registrar_pago_pedido', args=[pedido.id]),
            json.dumps({'monto': '1500.00', 'metodo_pago': 'transferencia', 'observaciones': 'Diferencia envío'}),
            content_type='application/json',
        )
        self.assertEqual(r_pago.status_code, 200)
        pedido.refresh_from_db()
        self.assertEqual(pedido.metodo_pago, 'mercado_pago')
        self.assertEqual(pedido.deuda, Decimal('0.00'))
        self.assertEqual(pedido.monto_pagado, Decimal('16000.00'))

        # 3) Reducción de envío ($6.000 -> $3.500 => -$2.500) genera saldo a favor sin tocar pagos
        tarifa_baja = [{'codigo': 'CP', 'nombre': 'Correo Argentino Clásico', 'precio': Decimal('3500.00'), 'plazo': '3 a 5 días'}]
        with mock.patch('pedidos.servicios_ventas.cotizar_correo_argentino', return_value=tarifa_baja):
            _, r_baja = self._preview_y_confirmar(
                url_edit,
                {
                    'items': [{'item_id': item.id, 'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 1}],
                    'envio': {
                        'calle_numero': 'Calle 7 1234',
                        'localidad': 'La Plata',
                        'provincia': 'Buenos Aires',
                        'codigo_postal': '1900',
                        'tipo_correo': 'domicilio',
                        'servicio_correo': 'CP',
                    },
                },
                motivo='Volvió a elegir dirección original',
            )
        self.assertEqual(r_baja.status_code, 200, r_baja.content)
        pedido.refresh_from_db()
        self.assertEqual(pedido.total, Decimal('13500.00'))
        self.assertEqual(pedido.monto_pagado, Decimal('16000.00'))
        self.assertEqual(pedido.deuda, Decimal('0.00'))
        self.assertEqual(pedido.saldo_a_favor, Decimal('2500.00'))
        self.assertEqual(HistorialModificacionVenta.objects.filter(pedido=pedido).count(), 2)

        # 4) Error en API de Correo Argentino bloquea sin inventar costo
        with mock.patch('pedidos.servicios_ventas.cotizar_correo_argentino', side_effect=ErrorEnvio('MiCorreo caído')):
            r_err = self.admin_client.post(
                url_recalc,
                json.dumps({'envio': {'calle_numero': 'X 1', 'localidad': 'Cordoba', 'provincia': 'Cordoba', 'codigo_postal': '5000'}}),
                content_type='application/json',
            )
        self.assertEqual(r_err.status_code, 400)
        self.assertIn('MiCorreo caído', r_err.json()['error'])

    def test_pedido_bloqueos_mp_pendiente_etiqueta_tracking_enviado_nc_y_local(self):
        # 1) Pedido MP pendiente con link activo -> BLOQUEADO
        p_mp_pend = self._crear_pedido_web(estado='pendiente', metodo_pago='mercado_pago', con_pago_mp=False)
        r1 = self.admin_client.post(
            reverse('pedidos:editar_pedido', args=[p_mp_pend.id]),
            json.dumps({'confirmar': False, 'items': []}),
            content_type='application/json',
        )
        self.assertEqual(r1.status_code, 400)
        self.assertIn('link de Mercado Pago pendiente', r1.json()['error'])

        # 2) Pedido con tracking cargado -> BLOQUEADO
        p_track = self._crear_pedido_web(estado='preparando_envio')
        p_track.envio.tracking = 'AR123456789'
        p_track.envio.save()
        r2 = self.admin_client.post(
            reverse('pedidos:editar_pedido', args=[p_track.id]),
            json.dumps({'confirmar': False, 'items': []}),
            content_type='application/json',
        )
        self.assertEqual(r2.status_code, 400)
        self.assertIn('seguimiento', r2.json()['error'])

        # 3) Pedido en estado enviado -> BLOQUEADO
        p_env = self._crear_pedido_web(estado='enviado')
        r3 = self.admin_client.post(
            reverse('pedidos:editar_pedido', args=[p_env.id]),
            json.dumps({'confirmar': False, 'items': []}),
            content_type='application/json',
        )
        self.assertEqual(r3.status_code, 400)

        # 4) Pedido retiro local: rechaza dirección si sigue en local, pero permite pasar a envío (y volver a local)
        op_caba_web = OpcionEnvioFlex.objects.create(nombre='CABA', precio=Decimal('4500.00'), zonas='CABA, Palermo', activo=True)
        p_local = self._crear_pedido_web(estado='listo_retirar', metodo_entrega='local', costo_envio=Decimal('0.00'))
        r4 = self.admin_client.post(
            reverse('pedidos:recalcular_envio_pedido', args=[p_local.id]),
            json.dumps({'envio': {'calle_numero': 'Calle 1 100', 'codigo_postal': '1900'}}),
            content_type='application/json',
        )
        self.assertEqual(r4.status_code, 400)
        self.assertIn('retiro en local', r4.json()['error'])

        # 4b) Pasar pedido web de Retiro en local -> Envío Flex (recalcula costo, crea EnvioPedido y ajusta estado)
        it_loc = p_local.items.get()
        r_recalc_flex = self.admin_client.post(
            reverse('pedidos:recalcular_envio_pedido', args=[p_local.id]),
            json.dumps({
                'envio': {
                    'metodo_entrega': 'flex',
                    'calle_numero': 'Honduras 4500',
                    'localidad': 'Palermo',
                    'provincia': 'CABA',
                    'codigo_postal': '1414',
                }
            }),
            content_type='application/json',
        )
        self.assertEqual(r_recalc_flex.status_code, 200, r_recalc_flex.content)
        self.assertEqual(r_recalc_flex.json()['costo_original'], '0.00')
        self.assertEqual(r_recalc_flex.json()['costo_nuevo'], '4500.00')
        self.assertEqual(r_recalc_flex.json()['diferencia_envio'], '4500.00')

        _, r_to_flex = self._preview_y_confirmar(
            reverse('pedidos:editar_pedido', args=[p_local.id]),
            {
                'items': [{'item_id': it_loc.id, 'variante_id': it_loc.variante_id, 'color': it_loc.color_nombre, 'cantidad': it_loc.cantidad}],
                'envio': {
                    'metodo_entrega': 'flex',
                    'calle_numero': 'Honduras 4500',
                    'localidad': 'Palermo',
                    'provincia': 'CABA',
                    'codigo_postal': '1414',
                },
            },
            motivo='Clienta pidió envío a domicilio en Palermo',
        )
        self.assertEqual(r_to_flex.status_code, 200, r_to_flex.content)
        p_local.refresh_from_db()
        self.assertEqual(p_local.metodo_entrega, 'flex')
        self.assertEqual(p_local.estado, 'en_preparacion')
        self.assertEqual(p_local.opcion_flex_id, op_caba_web.id)
        self.assertEqual(p_local.costo_envio, Decimal('4500.00'))
        self.assertEqual(p_local.total, Decimal('14500.00'))
        self.assertEqual(p_local.deuda, Decimal('4500.00'))
        self.assertTrue(EnvioPedido.objects.filter(pedido=p_local, proveedor='flex', costo=Decimal('4500.00')).exists())

        # 4c) Volver pedido web de Envío Flex -> Retiro en local sin motivo (opcional)
        _, r_to_local = self._preview_y_confirmar(
            reverse('pedidos:editar_pedido', args=[p_local.id]),
            {
                'items': [{'item_id': it_loc.id, 'variante_id': it_loc.variante_id, 'color': it_loc.color_nombre, 'cantidad': it_loc.cantidad}],
                'envio': {'metodo_entrega': 'local'},
            },
            motivo='',
        )
        self.assertEqual(r_to_local.status_code, 200, r_to_local.content)
        p_local.refresh_from_db()
        self.assertEqual(p_local.metodo_entrega, 'local')
        self.assertEqual(p_local.costo_envio, Decimal('0.00'))
        self.assertEqual(p_local.total, Decimal('10000.00'))
        self.assertEqual(p_local.deuda, Decimal('0.00'))
        self.assertFalse(EnvioPedido.objects.filter(pedido=p_local).exists())

        # 5) PedidoItem con NotaCreditoItem -> NO dispara ProtectedError y no permite eliminar ni devolver doble
        p_nc = self._crear_pedido_web(estado='aceptado', metodo_entrega='local', costo_envio=Decimal('0.00'))
        it_nc = p_nc.items.get()
        it_nc.cantidad = 2
        it_nc.precio_total = Decimal('20000.00')
        it_nc.save()
        nc = NotaCredito.objects.create(pedido=p_nc, monto=Decimal('10000.00'), estado='vigente')
        NotaCreditoItem.objects.create(nota_credito=nc, pedido_item=it_nc, cantidad=1)
        r5 = self.admin_client.post(
            reverse('pedidos:editar_pedido', args=[p_nc.id]),
            json.dumps({
                'confirmar': False,
                'items': [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}],
            }),
            content_type='application/json',
        )
        self.assertEqual(r5.status_code, 400)
        self.assertIn('notas de crédito', r5.json()['error'])

    def test_pedido_flex_recalcula_envio_y_respeta_descuentos_historicos(self):
        op_lp = OpcionEnvioFlex.objects.create(nombre='La Plata', precio=Decimal('3000.00'), zonas='La Plata', activo=True)
        op_caba = OpcionEnvioFlex.objects.create(nombre='CABA', precio=Decimal('5000.00'), zonas='CABA, Capital Federal', activo=True)
        pedido = self._crear_pedido_web(
            estado='pendiente',
            metodo_entrega='flex',
            metodo_pago='transferencia',
            costo_envio=Decimal('3000.00'),
            con_pago_mp=False,
            cupon_pct=10,
            desc_pago_pct=Decimal('10.00'),
        )
        pedido.opcion_flex = op_lp
        pedido.save(update_fields=['opcion_flex'])
        item = pedido.items.get()

        # Cambiar dirección fuera de zona Flex -> bloquea sin inventar costo
        r_fuera = self.admin_client.post(
            reverse('pedidos:recalcular_envio_pedido', args=[pedido.id]),
            json.dumps({
                'envio': {'calle_numero': 'San Martín 1', 'localidad': 'Bariloche', 'provincia': 'Río Negro', 'codigo_postal': '8400', 'opcion_flex_id': op_lp.id}
            }),
            content_type='application/json',
        )
        self.assertEqual(r_fuera.status_code, 400)

        # Cambiar dirección a CABA con op_caba ($5.000) y subir cantidad a 2
        _, r_ok = self._preview_y_confirmar(
            reverse('pedidos:editar_pedido', args=[pedido.id]),
            {
                'items': [{'item_id': item.id, 'variante_id': self.var_remera_m.id, 'color': 'Negro', 'cantidad': 2}],
                'envio': {
                    'calle_numero': 'Av. Santa Fe 1200',
                    'localidad': 'CABA',
                    'provincia': 'Capital Federal',
                    'codigo_postal': '1059',
                    'opcion_flex_id': op_caba.id,
                },
            },
            motivo='Sumó una remera y cambió entrega a CABA',
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        pedido.refresh_from_db()
        # Subtotal 20.000 - 10% cupón (2.000) = 18.000 + envío 5.000 = 23.000 - 10% transf (2.300) = 20.700
        self.assertEqual(pedido.costo_envio, Decimal('5000.00'))
        self.assertEqual(pedido.descuento_monto, Decimal('2000.00'))
        self.assertEqual(pedido.descuento_pago_monto, Decimal('2300.00'))
        self.assertEqual(pedido.total, Decimal('20700.00'))

    def test_pedido_web_no_se_puede_eliminar_ni_desde_django_admin(self):
        pedido = self._crear_pedido_web(estado='pendiente', metodo_pago='transferencia', con_pago_mp=False)
        req = RequestFactory().get('/admin/')
        req.user = self.admin_user

        site = AdminSite()
        pedido_admin = PedidoAdmin(Pedido, site)
        item_admin = PedidoItemAdmin(PedidoItem, site)
        venta_admin = VentaLocalAdmin(VentaLocal, site)

        self.assertFalse(pedido_admin.has_delete_permission(req, pedido))
        self.assertNotIn('delete_selected', pedido_admin.get_actions(req))
        self.assertFalse(item_admin.has_delete_permission(req))
        self.assertNotIn('delete_selected', item_admin.get_actions(req))
        # VentaLocalAdmin tampoco permite borrado físico destructivo en Django Admin
        self.assertFalse(venta_admin.has_delete_permission(req))
        self.assertNotIn('delete_selected', venta_admin.get_actions(req))

        # No existe endpoint de eliminación para Pedido web
        resp = self.admin_client.post(f'/pedidos/{pedido.id}/eliminar/')
        self.assertEqual(resp.status_code, 404)

    def test_pedido_stock_no_descontado_swap_variante_idempotencia_permisos_y_vistas(self):
        # 1) Pedido sin stock_descontado: reducir/quitar no devuelve stock nunca descontado
        p_sin_stock = self._crear_pedido_web(
            estado='pendiente', metodo_entrega='local', metodo_pago='transferencia',
            costo_envio=Decimal('0.00'), con_pago_mp=False, stock_descontado=False,
        )
        it = p_sin_stock.items.get()
        stock_negro_antes = self.vc_remera_m_negro.stock
        stock_jean_antes = self.var_jean_m.stock
        _, r_ok = self._preview_y_confirmar(
            reverse('pedidos:editar_pedido', args=[p_sin_stock.id]),
            {'items': [{'item_id': it.id, 'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}]},
            motivo='Cambió producto en pedido sin stock descontado',
        )
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        self.vc_remera_m_negro.refresh_from_db()
        self.var_jean_m.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, stock_negro_antes)
        self.assertEqual(self.var_jean_m.stock, stock_jean_antes)

        # 2) Pedido con stock_descontado=True: swap atómico, stock insuficiente, idempotencia y conflicto 409
        p_con_stock = self._crear_pedido_web(estado='aceptado', metodo_entrega='local', costo_envio=Decimal('0.00'))
        it2 = p_con_stock.items.get()
        url_edit = reverse('pedidos:editar_pedido', args=[p_con_stock.id])
        r_insuf = self.admin_client.post(
            url_edit,
            json.dumps({
                'confirmar': False,
                'items': [{'item_id': it2.id, 'variante_id': self.var_remera_l.id, 'color': 'Negro', 'cantidad': 99}],
            }),
            content_type='application/json',
        )
        self.assertEqual(r_insuf.status_code, 400)

        prev, r_swap = self._preview_y_confirmar(
            url_edit,
            {'items': [{'item_id': it2.id, 'variante_id': self.var_remera_l.id, 'color': 'Negro', 'cantidad': 1}]},
            motivo='Cambio de talle M a L en pedido web',
        )
        self.assertEqual(r_swap.status_code, 200, r_swap.content)
        self.vc_remera_m_negro.refresh_from_db()
        self.vc_remera_l_negro.refresh_from_db()
        self.assertEqual(self.vc_remera_m_negro.stock, stock_negro_antes + 1)
        self.assertEqual(self.vc_remera_l_negro.stock, 3)

        # Reintento con mismo operacion_id es idempotente (no mueve stock de nuevo)
        r_dup = self.admin_client.post(
            url_edit,
            json.dumps({
                'confirmar': True,
                'operacion_id': prev['operacion_id'],
                'estado_hash': prev['estado_hash'],
                'motivo': 'Cambio de talle M a L en pedido web',
                'items': [{'item_id': it2.id, 'variante_id': self.var_remera_l.id, 'color': 'Negro', 'cantidad': 1}],
            }),
            content_type='application/json',
        )
        self.assertEqual(r_dup.status_code, 200)
        self.assertTrue(r_dup.json()['duplicado'])
        self.vc_remera_l_negro.refresh_from_db()
        self.assertEqual(self.vc_remera_l_negro.stock, 3)

        # GET de detalle_pedido y editar_pedido renderizan OK (sin botón eliminar)
        resp_det = self.admin_client.get(reverse('pedidos:detalle_pedido', args=[p_con_stock.id]))
        self.assertEqual(resp_det.status_code, 200)
        self.assertContains(resp_det, 'Historial de modificaciones')
        resp_ed = self.admin_client.get(url_edit)
        self.assertEqual(resp_ed.status_code, 200)

        # Permisos: clienta común no accede a ningún endpoint admin de edición/eliminación
        self.assertNotEqual(self.cliente_client.post(url_edit, json.dumps({}), content_type='application/json').status_code, 200)
        self.assertNotEqual(
            self.cliente_client.post(
                reverse('pedidos:recalcular_envio_pedido', args=[p_con_stock.id]),
                json.dumps({}),
                content_type='application/json',
            ).status_code,
            200,
        )

    def test_eliminacion_sin_pagos_acreditado_historica_incoherente_y_dashboard(self):
        # 1) Venta sin pagos (100% deuda): elimina limpio sin exigir estado_conciliacion
        venta_deuda = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}],
            metodo_pago='tarjeta',
            nueva_deuda='25000',
        )
        url_elim = reverse('pedidos:eliminar_venta_local', args=[venta_deuda.id])
        _, r_ok = self._preview_y_confirmar(url_elim, {}, motivo='Venta fiada cancelada')
        self.assertEqual(r_ok.status_code, 200, r_ok.content)
        self.cliente.refresh_from_db()
        self.assertEqual(self.cliente.deuda_total, Decimal('0.00'))
        self.var_jean_m.refresh_from_db()
        self.assertEqual(self.var_jean_m.stock, 6)
        # No aparece en actividad reciente ni deudas de dashboard_admin
        dash = self.admin_client.get(reverse('users:dashboard_admin'))
        self.assertEqual(dash.status_code, 200)
        self.assertNotContains(dash, f'Venta presencial <strong>#{venta_deuda.id}</strong>')

        # 2) Venta histórica con total incoherente respecto de ítems (p. ej. ítem perdido pre-0035) -> bloqueada
        venta_incoherente = VentaLocal.objects.create(
            cliente=self.cliente, total=Decimal('99000.00'), monto_pagado=Decimal('99000.00'), stock_descontado=True
        )
        VentaLocalItem.objects.create(
            venta=venta_incoherente, producto=self.prod_jean, variante=self.var_jean_m, color='',
            cantidad=1, precio_unitario=Decimal('25000.00'), subtotal=Decimal('25000.00'),
        )
        r_inc = self.admin_client.post(
            reverse('pedidos:eliminar_venta_local', args=[venta_incoherente.id]),
            json.dumps({'confirmar': False}),
            content_type='application/json',
        )
        self.assertEqual(r_inc.status_code, 400)
        self.assertIn('no coinciden con el total histórico', r_inc.json()['error'])

        # 3) Venta con pago: acreditado sin observación falla; con observación funciona
        venta_pagada = self._crear_venta_local_via_vista(
            [{'variante_id': self.var_jean_m.id, 'color': '', 'cantidad': 1}], metodo_pago='tarjeta', nueva_deuda='0'
        )
        url_elim_p = reverse('pedidos:eliminar_venta_local', args=[venta_pagada.id])
        d_prev = self.admin_client.post(url_elim_p, json.dumps({'confirmar': False}), content_type='application/json').json()
        r_sin_obs = self.admin_client.post(
            url_elim_p,
            json.dumps({
                'confirmar': True,
                'operacion_id': d_prev['operacion_id'],
                'estado_hash': d_prev['estado_hash'],
                'motivo': 'Error de caja',
                'estado_conciliacion': 'acreditado',
                'observacion_conciliacion': '',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_sin_obs.status_code, 400)
        r_con_obs = self.admin_client.post(
            url_elim_p,
            json.dumps({
                'confirmar': True,
                'operacion_id': d_prev['operacion_id'],
                'estado_hash': d_prev['estado_hash'],
                'motivo': 'Error de caja',
                'estado_conciliacion': 'acreditado',
                'observacion_conciliacion': 'Quedó acreditado para próxima compra en el local.',
            }),
            content_type='application/json',
        )
        self.assertEqual(r_con_obs.status_code, 200, r_con_obs.content)
        self.assertEqual(PagoVentaLocal.objects.get(venta_id=venta_pagada.id).estado_conciliacion, 'acreditado')

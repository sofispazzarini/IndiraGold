import re
from datetime import timedelta
from unittest.mock import patch
from django.db import connection
from django.db.models.signals import post_save
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.contrib.auth.models import User

from productos.models import Categoria, Color, Proveedor, Producto, Talle, Variante, VarianteColor
from users.models import Cliente
from pedidos.models import Pedido, PedidoItem
from carritos.models import Carrito, CarritoItem
from decimal import Decimal
from django.contrib.auth.hashers import make_password
from carritos.utils import SESSION_CART_COLORS_KEY, SESSION_CART_STARTED_AT_KEY, get_or_create_cart


class AgregarProductoCarritoTests(TestCase):
	def setUp(self):
		self.categoria = Categoria.objects.create(nombre="Cat")
		self.proveedor = Proveedor.objects.create(nombre="Prov", telefono="123")
		self.talle = Talle.objects.create(nombre="M")
		self.producto = Producto.objects.create(
			codigo="P-001",
			nombre="Producto 1",
			tipo="Tipo",
			tela="Tela",
			descripcion="Desc",
			precio="10.00",
			stock=1,
			categoria=self.categoria,
			proveedor=self.proveedor,
			activo=True,
		)
		self.variante = Variante.objects.create(
			producto=self.producto,
			talle=self.talle,
			stock=1,
			precio="10.00",
			activa=True,
			qr_code="QR-001",
		)
		self.user = User.objects.create_user(username="12345678", password="testpass123", first_name="Cliente")
		self.cliente = Cliente.objects.create(user=self.user, dni="12345678", telefono="123456")

	def test_agregar_producto_con_stock_lo_incorpora_en_sesion(self):
		# El carrito se arma por talle (variante), no por producto
		url = reverse("carritos:agregar_producto")
		res = self.client.post(url, {"variante_id": self.variante.id, "next": "/home/"})
		self.assertEqual(res.status_code, 200)

		session = self.client.session
		self.assertIn("carrito", session)
		self.assertEqual(session["carrito"].get(str(self.variante.id)), 1)

	def test_agregar_producto_sin_stock_no_incrementa(self):
		url = reverse("carritos:agregar_producto")
		self.client.post(url, {"variante_id": self.variante.id, "next": "/home/"})
		res = self.client.post(url, {"variante_id": self.variante.id, "next": "/home/"})
		self.assertEqual(res.status_code, 200)
		session = self.client.session
		self.assertEqual(session["carrito"].get(str(self.variante.id)), 1)

	def test_eliminar_producto_lo_quita_del_carrito_y_recalcula(self):
		agregar_url = reverse("carritos:agregar_producto")
		eliminar_url = reverse("carritos:eliminar_producto")

		self.client.post(agregar_url, {"variante_id": self.variante.id, "next": "/home/"})
		res = self.client.post(eliminar_url, {"variante_id": self.variante.id, "next": "/home/"})
		self.assertEqual(res.status_code, 200)

		session = self.client.session
		self.assertNotIn(str(self.variante.id), session.get("carrito", {}))

		# Al renderizar home_publico.html, el total y count deben quedar en 0
		self.assertIsNotNone(res.context)
		self.assertEqual(res.context["cart_count"], 0)
		self.assertIn(res.context["cart_total"], (0, Decimal("0")))

	def test_carrito_expirado_se_limpia_y_se_reinicia_al_agregar(self):
		url = reverse("carritos:agregar_producto")
		session = self.client.session
		session["carrito"] = {str(self.variante.id): 1}
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp()) - 3700
		session.save()

		res = self.client.post(url, {"variante_id": self.variante.id, "next": "/home/"})
		self.assertEqual(res.status_code, 200)

		session = self.client.session
		self.assertEqual(session["carrito"].get(str(self.variante.id)), 1)
		self.assertIn(SESSION_CART_STARTED_AT_KEY, session)

	def test_expirar_carrito_endpoint_vacia_carrito(self):
		session = self.client.session
		session["carrito"] = {str(self.variante.id): 1}
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp())
		session.save()

		url = reverse("carritos:expirar_carrito")
		res = self.client.post(url, {"next": "/home/"}, HTTP_X_REQUESTED_WITH="XMLHttpRequest")
		self.assertEqual(res.status_code, 200)

		session = self.client.session
		self.assertEqual(session.get("carrito", {}), {})
		self.assertNotIn(SESSION_CART_STARTED_AT_KEY, session)

	def test_confirmar_compra_redirige_al_checkout_sin_crear_pedido(self):
		# El flujo viejo creaba el pedido y descontaba stock sin pasar por el checkout:
		# ahora todas las compras van por el checkout.
		self.client.force_login(self.user)
		session = self.client.session
		session["carrito"] = {str(self.variante.id): 1}
		session.save()

		url = reverse("carritos:confirmar_compra")
		res = self.client.post(url, {"next": "/home/"})
		self.assertEqual(res.status_code, 302)
		self.assertEqual(res.url, reverse("pedidos:checkout"))
		self.assertFalse(Pedido.objects.filter(cliente=self.cliente).exists())

	def test_confirmar_compra_sin_login_redirige_a_login(self):
		url = reverse("carritos:confirmar_compra")
		res = self.client.post(url, {"next": "/home/"})
		self.assertEqual(res.status_code, 302)
		self.assertIn("/users/login/", res.url)

	def test_login_con_carrito_previo_vencido_conserva_producto_agregado_como_invitada(self):
		# Caso real reportado: la clienta ya tenía un Carrito activo de una visita anterior
		# cuyo expires_at venció hace horas; agrega un producto como invitada y hace login.
		carrito_viejo = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() - timedelta(hours=3),
		)

		res_add = self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1, "next": "/"},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertEqual(res_add.status_code, 200)

		res_login = self.client.post(
			reverse("users:login"),
			{"username": self.user.username, "password": "testpass123"},
		)
		self.assertEqual(res_login.status_code, 302)
		self.assertEqual(res_login.url, reverse("pedidos:checkout"))

		res_checkout = self.client.get(reverse("pedidos:checkout"))
		self.assertEqual(res_checkout.status_code, 200)
		carrito_viejo.refresh_from_db()
		self.assertGreater(carrito_viejo.expires_at, timezone.now())
		self.assertEqual(CarritoItem.objects.filter(carrito=carrito_viejo, variante=self.variante).count(), 1)
		self.assertEqual(CarritoItem.objects.get(carrito=carrito_viejo).cantidad, 1)
		self.assertNotContains(res_checkout, "Tu carrito expiró")

	def test_login_con_carrito_previo_vencido_con_items_viejos_limpia_viejos_y_conserva_nuevo(self):
		otro_talle = Talle.objects.create(nombre="L")
		otra_variante = Variante.objects.create(
			producto=self.producto, talle=otro_talle, stock=2, precio="10.00", activa=True, qr_code="QR-002",
		)
		carrito_viejo = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() - timedelta(hours=2),
		)
		CarritoItem.objects.create(
			carrito=carrito_viejo, variante=otra_variante, cantidad=1, precio_unitario=Decimal("10.00"), precio_total=Decimal("10.00"),
		)

		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.client.post(reverse("users:login"), {"username": self.user.username, "password": "testpass123"})

		self.assertFalse(CarritoItem.objects.filter(carrito=carrito_viejo, variante=otra_variante).exists())
		self.assertTrue(CarritoItem.objects.filter(carrito=carrito_viejo, variante=self.variante, cantidad=1).exists())

	def test_sesion_expirada_no_borra_ni_pisa_carrito_autenticado_vigente(self):
		self.variante.stock = 3
		self.variante.save(update_fields=["stock"])
		self.client.force_login(self.user)
		carrito = Carrito.objects.create(
			cliente=self.cliente, activo=True, expires_at=timezone.now() + timedelta(minutes=45),
		)
		CarritoItem.objects.create(
			carrito=carrito, variante=self.variante, cantidad=2, precio_unitario=Decimal("10.00"), precio_total=Decimal("20.00"),
		)
		session = self.client.session
		session["carrito"] = {str(self.variante.id): 2}
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp()) - 7200
		session.save()

		res = self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertEqual(res.status_code, 200)
		self.assertEqual(CarritoItem.objects.get(carrito=carrito, variante=self.variante).cantidad, 3)
		self.assertNotContains(res, "expiró")

	def test_no_permite_agregar_ni_sumar_producto_inactivo(self):
		self.producto.activo = False
		self.producto.save(update_fields=["activo"])

		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertEqual(self.client.session.get("carrito", {}), {})

		res_sumar = self.client.post(reverse("carritos:sumar_producto"), {"cart_key": str(self.variante.id)})
		self.assertEqual(res_sumar.status_code, 302)
		self.assertEqual(self.client.session.get("carrito", {}), {})

	def test_sumar_y_restar_rechazan_open_redirect(self):
		for nombre_url in ("carritos:sumar_producto", "carritos:restar_producto"):
			res = self.client.post(
				reverse(nombre_url),
				{"cart_key": str(self.variante.id), "next": "https://evil.example/phish"},
			)
			self.assertEqual(res.status_code, 302)
			self.assertEqual(res.url, reverse("home:home"))

	def test_login_no_fusiona_ni_reactiva_carrito_invitado_vencido(self):
		# Reproducción H-01: invitada agrega producto, pasa >1h y va directo a POST /users/login/
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		session = self.client.session
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp()) - 7200
		session.save()

		# También existe un carrito de invitado vencido en BD para la misma sesión
		carrito_invitado_bd = Carrito.objects.create(
			session_id=session.session_key,
			cliente=None,
			activo=True,
			expires_at=timezone.now() - timedelta(hours=2),
		)
		CarritoItem.objects.create(
			carrito=carrito_invitado_bd,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)

		res_login = self.client.post(
			reverse("users:login"),
			{"username": self.user.username, "password": "testpass123"},
		)
		self.assertEqual(res_login.status_code, 302)
		self.assertEqual(res_login.url, reverse("users:dashboard_cliente"))
		self.assertFalse(CarritoItem.objects.filter(carrito__cliente=self.cliente).exists())
		carrito_invitado_bd.refresh_from_db()
		self.assertFalse(carrito_invitado_bd.activo)
		self.assertFalse(carrito_invitado_bd.items.exists())

	def test_confirmar_direccion_no_fusiona_carrito_invitado_vencido(self):
		# Reproducción H-01 en registro: carrito de invitada vencido antes de confirmar dirección
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		session = self.client.session
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp()) - 7200
		session["email_verificado"] = True
		session["registro_data"] = {
			"nombre": "Ana",
			"apellido": "Perez",
			"email": "ana.vencida@example.com",
			"dni": "39111222",
			"telefono": "2215550000",
			"etiqueta": "Casa",
			"calle": "Calle 7",
			"numero": "123",
			"ciudad": "La Plata",
			"provincia": "Buenos Aires",
			"codigo_postal": "1900",
			"referencia": "",
			"password_hash": make_password("IndiraSegura2026!"),
		}
		session.save()

		res = self.client.post(
			reverse("users:confirmar_direccion"),
			{
				"ubicacion_origen": "automatica",
				"latitud": "-34.921450",
				"longitud": "-57.954530",
			},
		)
		self.assertEqual(res.status_code, 302)
		self.assertEqual(res.url, reverse("home:home"))
		nuevo_cliente = Cliente.objects.get(dni="39111222")
		self.assertFalse(CarritoItem.objects.filter(carrito__cliente=nuevo_cliente).exists())

	def test_sumar_producto_autenticado_con_carrito_vacio_vencido_renueva_expiracion(self):
		# Reproducción H-02: carrito autenticado vacío con expires_at vencido no debe borrar el ítem recién creado
		self.client.force_login(self.user)
		carrito_vencido = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() - timedelta(hours=2),
		)

		res_sumar = self.client.post(
			reverse("carritos:sumar_producto"),
			{"cart_key": str(self.variante.id)},
		)
		self.assertEqual(res_sumar.status_code, 302)
		res_home = self.client.get(reverse("home:home"))
		self.assertEqual(res_home.status_code, 200)

		carrito_vencido.refresh_from_db()
		self.assertGreater(carrito_vencido.expires_at, timezone.now())
		self.assertEqual(CarritoItem.objects.filter(carrito=carrito_vencido, variante=self.variante).count(), 1)
		self.assertNotContains(res_home, "Tu carrito expiró")

	def test_sumar_y_restar_invitado_con_sesion_vencida_y_limpieza_al_vaciar(self):
		# H-02: sumar/restar sobre sesión vencida expira y no revive el ítem viejo
		self.variante.stock = 3
		self.variante.save(update_fields=["stock"])
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		session = self.client.session
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp()) - 7200
		session.save()

		self.client.post(reverse("carritos:sumar_producto"), {"cart_key": str(self.variante.id)})
		self.assertEqual(self.client.session.get("carrito", {}), {})
		self.assertNotIn(SESSION_CART_STARTED_AT_KEY, self.client.session)

		# Agregar nuevamente, restar hasta 0 y comprobar limpieza total de sesión
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertIn(SESSION_CART_STARTED_AT_KEY, self.client.session)
		self.client.post(reverse("carritos:restar_producto"), {"cart_key": str(self.variante.id)})
		self.assertNotIn("carrito", self.client.session)
		self.assertNotIn(SESSION_CART_COLORS_KEY, self.client.session)
		self.assertNotIn(SESSION_CART_STARTED_AT_KEY, self.client.session)

	def test_sumar_producto_rechaza_cart_key_manipulada_y_controla_stock_combinado(self):
		# H-02: claves inventadas no deben crear líneas paralelas ni superar el stock del talle
		self.variante.stock = 2
		self.variante.save(update_fields=["stock"])

		for clave_falsa in (f"{self.variante.id}::a", f"{self.variante.id}::b", f"{self.variante.id}::c"):
			self.client.post(reverse("carritos:sumar_producto"), {"cart_key": clave_falsa})

		carrito_sesion = self.client.session.get("carrito", {})
		self.assertEqual(len(carrito_sesion), 1)
		self.assertEqual(sum(carrito_sesion.values()), 2)

		# Si la variante usa stock por color (VarianteColor), un color inexistente se rechaza
		rojo = Color.objects.create(nombre="Rojo", codigo_hex="#FF0000")
		azul = Color.objects.create(nombre="Azul", codigo_hex="#0000FF")
		self.variante.colores.add(rojo, azul)
		VarianteColor.objects.create(variante=self.variante, color=rojo, stock=1, activo=True)
		VarianteColor.objects.create(variante=self.variante, color=azul, stock=1, activo=True)

		self.client.session.flush()
		self.client.post(reverse("carritos:sumar_producto"), {"cart_key": f"{self.variante.id}::inventado"})
		self.assertEqual(self.client.session.get("carrito", {}), {})

	def test_fusion_con_color_hex_mayusculas_o_none_no_duplica_ni_supera_stock(self):
		# Reproducción H-03: Color con hex en mayúsculas (#FF0000) y stock=2 no debe duplicar filas
		self.variante.stock = 2
		self.variante.save(update_fields=["stock"])
		rojo = Color.objects.create(nombre="Rojo", codigo_hex="#FF0000")
		self.variante.colores.add(rojo)
		VarianteColor.objects.create(variante=self.variante, color=rojo, stock=2, activo=True)

		carrito_auth = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		CarritoItem.objects.create(
			carrito=carrito_auth,
			variante=self.variante,
			color_nombre="Rojo",
			color_hex="#FF0000",
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)

		# Como invitada agrega 2 unidades del mismo color y luego inicia sesión
		res_add = self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 2, "color_nombre": "Rojo"},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertEqual(res_add.status_code, 200)
		self.client.post(reverse("users:login"), {"username": self.user.username, "password": "testpass123"})

		items = list(CarritoItem.objects.filter(carrito=carrito_auth, variante=self.variante))
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0].cantidad, 2)
		self.assertEqual(items[0].color_hex, "#ff0000")

		# Si un ítem previo tenía color_hex=None y el usuario vuelve a agregar el mismo color, tampoco duplica
		items[0].color_hex = None
		items[0].cantidad = 1
		items[0].save(update_fields=["color_hex", "cantidad", "precio_total"])
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1, "color_nombre": "Rojo"},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		items_post = list(CarritoItem.objects.filter(carrito=carrito_auth, variante=self.variante))
		self.assertEqual(len(items_post), 1)
		self.assertEqual(items_post[0].cantidad, 2)

	def test_stock_combinado_variante_compartida_entre_colores_en_fusion_y_checkout(self):
		# H-02/H-03: variante sin VarianteColor con 2 colores compartiendo variante.stock=2
		self.variante.stock = 2
		self.variante.save(update_fields=["stock"])
		rojo = Color.objects.create(nombre="Rojo", codigo_hex="#ff0000")
		azul = Color.objects.create(nombre="Azul", codigo_hex="#0000ff")
		self.variante.colores.add(rojo, azul)

		carrito_auth = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		item_rojo = CarritoItem.objects.create(
			carrito=carrito_auth,
			variante=self.variante,
			color_nombre="Rojo",
			color_hex="#ff0000",
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)

		# Invitada agrega 2 de Azul -> al fusionar con 1 de Rojo, Azul debe ajustarse a 1 (total combinado = 2)
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 2, "color_nombre": "Azul"},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.client.post(reverse("users:login"), {"username": self.user.username, "password": "testpass123"})

		total_combinado = sum(CarritoItem.objects.filter(carrito=carrito_auth, variante=self.variante).values_list("cantidad", flat=True))
		self.assertEqual(total_combinado, 2)

		# Intentar aumentar en checkout o sumar_producto no puede superar el stock combinado (2)
		self.client.post(
			reverse("pedidos:aumentar_cantidad", args=[self.variante.id]),
			{"item_id": item_rojo.id},
		)
		self.client.post(
			reverse("carritos:sumar_producto"),
			{"cart_key": f"{self.variante.id}::rojo"},
		)
		total_tras_intentos = sum(CarritoItem.objects.filter(carrito=carrito_auth, variante=self.variante).values_list("cantidad", flat=True))
		self.assertEqual(total_tras_intentos, 2)

	def test_login_con_producto_inactivo_staff_admin_y_sesion_corrupta(self):
		# M-01: producto invitado desactivado antes del login no redirige a checkout vacío
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.producto.activo = False
		self.producto.save(update_fields=["activo"])

		res_login = self.client.post(
			reverse("users:login"),
			{"username": self.user.username, "password": "testpass123"},
		)
		self.assertEqual(res_login.status_code, 302)
		self.assertEqual(res_login.url, reverse("users:dashboard_cliente"))
		self.client.logout()

		# Restaurar producto activo para probar staff y superuser (M-01 + M-02)
		self.producto.activo = True
		self.producto.save(update_fields=["activo"])

		staff_user = User.objects.create_user(username="87654321", password="testpass123", is_staff=True)
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		res_staff = self.client.post(
			reverse("users:login"),
			{"username": staff_user.username, "password": "testpass123"},
		)
		self.assertEqual(res_staff.status_code, 302)
		self.assertEqual(res_staff.url, reverse("home:home"))
		self.assertNotIn("carrito", self.client.session)
		self.assertNotIn(SESSION_CART_STARTED_AT_KEY, self.client.session)
		self.client.logout()

		admin_user = User.objects.create_superuser(username="99999999", email="admin@test.com", password="testpass123")
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		res_admin = self.client.post(
			reverse("users:login"),
			{"username": admin_user.username, "password": "testpass123"},
		)
		self.assertEqual(res_admin.status_code, 302)
		self.assertEqual(res_admin.url, reverse("users:dashboard_admin"))
		self.assertNotIn("carrito", self.client.session)
		self.assertNotIn(SESSION_CART_STARTED_AT_KEY, self.client.session)
		self.client.logout()

		# Sesión corrupta no debe lanzar HTTP 500 al loguearse
		session = self.client.session
		session["carrito"] = {str(self.variante.id): "no-numerico"}
		session.save()
		res_corrupto = self.client.post(
			reverse("users:login"),
			{"username": self.user.username, "password": "testpass123"},
		)
		self.assertEqual(res_corrupto.status_code, 302)
		self.assertEqual(res_corrupto.url, reverse("users:dashboard_cliente"))

	def test_eliminar_mini_carrito_tras_alta_ajax_no_da_405(self):
		# Reproducción M-04: agregar por AJAX y eliminar desde el fragmento devuelto
		self.client.force_login(self.user)
		res_add = self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1, "next": reverse("home:home")},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertEqual(res_add.status_code, 200)
		html = res_add.content.decode("utf-8")
		match = re.search(r'name="next"\s+value="([^"]+)"', html)
		self.assertIsNotNone(match)
		next_val = match.group(1)
		self.assertNotEqual(next_val, reverse("carritos:agregar_producto"))
		self.assertEqual(next_val, reverse("home:home"))

		res_del = self.client.post(
			reverse("pedidos:eliminar_item_carrito", args=[self.variante.id]),
			{"cart_key": str(self.variante.id), "next": next_val},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
			follow=True,
		)
		self.assertEqual(res_del.status_code, 200)
		self.assertFalse(CarritoItem.objects.filter(carrito__cliente=self.cliente).exists())

	def test_fusion_carrito_invitado_bd_y_sesion_clave_legacy_no_duplica(self):
		# M-05: mismo ítem en carrito_invitado (BD) y en sesión con clave legacy sin sufijo de color
		self.variante.stock = 5
		self.variante.save(update_fields=["stock"])
		rojo = Color.objects.create(nombre="Rojo", codigo_hex="#FF0000")
		self.variante.colores.add(rojo)

		session = self.client.session
		session[SESSION_CART_STARTED_AT_KEY] = int(timezone.now().timestamp())
		session["carrito"] = {str(self.variante.id): 1}
		session[SESSION_CART_COLORS_KEY] = {str(self.variante.id): {"nombre": "Rojo", "hex": "#FF0000"}}
		session.save()

		carrito_inv = Carrito.objects.create(
			session_id=session.session_key,
			cliente=None,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		CarritoItem.objects.create(
			carrito=carrito_inv,
			variante=self.variante,
			color_nombre="Rojo",
			color_hex="#ff0000",
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)

		self.client.post(reverse("users:login"), {"username": self.user.username, "password": "testpass123"})
		items = list(CarritoItem.objects.filter(carrito__cliente=self.cliente, variante=self.variante))
		self.assertEqual(len(items), 1)
		self.assertEqual(items[0].cantidad, 1)

	def test_vincular_carrito_tolera_carritos_activos_duplicados_sin_multiple_objects_returned(self):
		# D-01: si existieran dos carritos activos para la misma clienta, ni login ni get_or_create_cart
		# deben lanzar Carrito.MultipleObjectsReturned.
		carrito_1 = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)

		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		res_login = self.client.post(
			reverse("users:login"),
			{"username": self.user.username, "password": "testpass123"},
		)
		self.assertEqual(res_login.status_code, 302)
		self.assertEqual(res_login.url, reverse("pedidos:checkout"))
		self.assertTrue(CarritoItem.objects.filter(carrito=carrito_1, variante=self.variante, cantidad=1).exists())

	def test_vincular_carrito_error_bd_en_un_item_usa_savepoint_y_fusiona_el_siguiente(self):
		# M-02 / D-02: provocar un error SQL real (NOT NULL constraint) después de ejecutar el INSERT real
		# del primer ítem dentro del savepoint. Sin `with transaction.atomic():` interno, el INSERT previo
		# del ítem 1 quedaría persistido en SQLite y no existiría ROLLBACK TO SAVEPOINT en SQL.
		talle_l = Talle.objects.create(nombre="L")
		variante_2 = Variante.objects.create(
			producto=self.producto,
			talle=talle_l,
			stock=3,
			precio="10.00",
			activa=True,
			qr_code="QR-D02",
		)
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": variante_2.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)

		inserts_item_1 = {"n": 0}

		def provocar_error_sql_real_en_item_1(sender, instance, created, **kwargs):
			if created and instance.variante_id == self.variante.id:
				inserts_item_1["n"] += 1
				# El INSERT real del ítem 1 ya corrió en SQL; ahora provocamos un IntegrityError real
				# en el motor de BD dentro del mismo savepoint para verificar ROLLBACK TO SAVEPOINT.
				with connection.cursor() as cursor:
					cursor.execute(
						"INSERT INTO carritos_carritoitem "
						"(carrito_id, variante_id, cantidad, precio_unitario, precio_total, created_at) "
						"VALUES (NULL, NULL, NULL, NULL, NULL, NULL)"
					)

		post_save.connect(provocar_error_sql_real_en_item_1, sender=CarritoItem, weak=False)
		try:
			with CaptureQueriesContext(connection) as queries:
				with self.assertLogs("carritos.utils", level="ERROR") as logs:
					res_login = self.client.post(
						reverse("users:login"),
						{"username": self.user.username, "password": "testpass123"},
					)
		finally:
			post_save.disconnect(provocar_error_sql_real_en_item_1, sender=CarritoItem)

		self.assertEqual(inserts_item_1["n"], 1)
		self.assertTrue(
			any("ROLLBACK TO SAVEPOINT" in q["sql"].upper() for q in queries),
			"Debe ejecutarse un ROLLBACK TO SAVEPOINT real en SQL para revertir el ítem fallido.",
		)
		self.assertEqual(res_login.status_code, 302)
		self.assertEqual(res_login.url, reverse("pedidos:checkout"))
		self.assertTrue(any("Error al fusionar ítem" in m for m in logs.output))
		# El INSERT real del primer ítem fue revertido por el savepoint; el segundo ítem se persistió sano.
		self.assertFalse(CarritoItem.objects.filter(carrito__cliente=self.cliente, variante=self.variante).exists())
		self.assertTrue(CarritoItem.objects.filter(carrito__cliente=self.cliente, variante=variante_2, cantidad=1).exists())
		carrito_user = Carrito.objects.filter(cliente=self.cliente, activo=True).first()
		self.assertGreater(carrito_user.expires_at, timezone.now())

	def test_sumar_producto_autenticado_con_carrito_vencido_con_items_vacia_y_no_recrea(self):
		# D-03: carrito autenticado vencido con ítems -> POST a sumar_producto debe vaciar, avisar y NO recrear.
		self.client.force_login(self.user)
		carrito_vencido = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() - timedelta(hours=2),
		)
		CarritoItem.objects.create(
			carrito=carrito_vencido,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)
		session = self.client.session
		session["carrito"] = {str(self.variante.id): 1}
		session.save()

		res = self.client.post(
			reverse("carritos:sumar_producto"),
			{"cart_key": str(self.variante.id)},
			follow=True,
		)
		self.assertEqual(res.status_code, 200)
		self.assertFalse(CarritoItem.objects.filter(carrito=carrito_vencido).exists())
		self.assertEqual(self.client.session.get("carrito", {}), {})
		mensajes = [str(m) for m in res.context["messages"]]
		self.assertTrue(any("Tu carrito expiró" in m for m in mensajes))
		self.assertFalse(any("Cantidad actualizada." in m for m in mensajes))

	def test_login_con_otra_cuenta_ya_autenticada_no_mezcla_carrito_entre_usuarios(self):
		# D-04: Usuario A autenticado con producto en carrito -> POST /users/login/ con Usuario B
		# sin logout previo NO debe fusionar el carrito de A en la cuenta de B.
		user_b = User.objects.create_user(username="22334455", password="testpass123", first_name="UsuariaB")
		cliente_b = Cliente.objects.create(user=user_b, dni="22334455", telefono="2215559999")

		self.client.force_login(self.user)
		self.client.post(
			reverse("carritos:agregar_producto"),
			{"variante_id": self.variante.id, "cantidad": 1},
			HTTP_X_REQUESTED_WITH="XMLHttpRequest",
		)
		self.assertTrue(CarritoItem.objects.filter(carrito__cliente=self.cliente, variante=self.variante).exists())
		self.assertEqual(self.client.session.get("carrito", {}).get(str(self.variante.id)), 1)

		res_login_b = self.client.post(
			reverse("users:login"),
			{"username": user_b.username, "password": "testpass123"},
		)
		self.assertEqual(res_login_b.status_code, 302)
		self.assertEqual(res_login_b.url, reverse("users:dashboard_cliente"))
		self.assertEqual(res_login_b.wsgi_request.user, user_b)
		self.assertFalse(CarritoItem.objects.filter(carrito__cliente=cliente_b).exists())
		self.assertEqual(self.client.session.get("carrito", {}), {})
		# El carrito de Usuario A sigue intacto en BD
		self.assertTrue(CarritoItem.objects.filter(carrito__cliente=self.cliente, variante=self.variante, cantidad=1).exists())

	def test_get_or_create_cart_reutiliza_tolera_duplicados_y_conserva_invitado(self):
		# D-01 en get_or_create_cart: reutilización secuencial, tolerancia determinista a duplicados
		# históricos, bloqueo solo al crear (sin bloquear en camino rápido) y flujo intacto de invitados.
		from django.contrib.auth.models import AnonymousUser
		from django.contrib.sessions.backends.db import SessionStore

		rf = RequestFactory()
		req_auth = rf.get("/")
		req_auth.user = self.user
		req_auth.session = SessionStore()
		req_auth.session.create()

		# 1) Dos llamadas secuenciales reutilizan el mismo carrito activo (y bloquean Cliente al crear)
		with patch.object(Cliente.objects, "select_for_update", wraps=Cliente.objects.select_for_update) as mock_lock:
			carrito_primero = get_or_create_cart(req_auth)
			self.assertEqual(mock_lock.call_count, 1)
			carrito_segundo = get_or_create_cart(req_auth)
			# En la segunda llamada ya existe carrito activo: camino rápido sin bloqueo innecesario
			self.assertEqual(mock_lock.call_count, 1)

		self.assertIsNotNone(carrito_primero)
		self.assertEqual(carrito_primero.pk, carrito_segundo.pk)
		self.assertEqual(Carrito.objects.filter(cliente=self.cliente, activo=True).count(), 1)

		# 2) Duplicados activos históricos: no falla con MultipleObjectsReturned y elige siempre el de menor id
		carrito_duplicado = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		self.assertGreater(carrito_duplicado.pk, carrito_primero.pk)
		self.assertEqual(get_or_create_cart(req_auth).pk, carrito_primero.pk)
		self.assertEqual(get_or_create_cart(req_auth).pk, carrito_primero.pk)

		# 3) Flujo de invitado: crea y reutiliza por session_id sin bloquear Cliente
		req_guest = rf.get("/")
		req_guest.user = AnonymousUser()
		req_guest.session = SessionStore()
		with patch.object(Cliente.objects, "select_for_update", wraps=Cliente.objects.select_for_update) as mock_lock_guest:
			carrito_inv_1 = get_or_create_cart(req_guest)
			carrito_inv_2 = get_or_create_cart(req_guest)
			mock_lock_guest.assert_not_called()

		self.assertIsNone(carrito_inv_1.cliente)
		self.assertEqual(carrito_inv_1.pk, carrito_inv_2.pk)
		self.assertEqual(carrito_inv_1.session_id, req_guest.session.session_key)

	def test_sumar_producto_usa_get_or_create_cart_sin_duplicar_y_respeta_invitados_y_admin(self):
		# A-01: sumar_producto debe usar get_or_create_cart(..., vaciar_vencido=False) en lugar de crear
		# Carrito manualmente, bloqueando Cliente al crear y reutilizando sin bloqueo cuando ya existe.
		self.variante.stock = 5
		self.variante.save(update_fields=["stock"])
		self.client.force_login(self.user)
		self.assertFalse(Carrito.objects.filter(cliente=self.cliente, activo=True).exists())

		with patch("carritos.views.get_or_create_cart", wraps=get_or_create_cart) as mock_get_cart:
			with patch.object(Cliente.objects, "select_for_update", wraps=Cliente.objects.select_for_update) as mock_lock:
				res_1 = self.client.post(
					reverse("carritos:sumar_producto"),
					{"cart_key": str(self.variante.id)},
				)
				self.assertEqual(res_1.status_code, 302)
				self.assertEqual(mock_get_cart.call_count, 1)
				self.assertEqual(mock_get_cart.call_args.kwargs.get("vaciar_vencido"), False)
				self.assertEqual(mock_lock.call_count, 1)

				carritos_tras_1 = list(Carrito.objects.filter(cliente=self.cliente, activo=True))
				self.assertEqual(len(carritos_tras_1), 1)
				carrito_id_1 = carritos_tras_1[0].pk

				# Segunda llamada con carrito ya existente: reutiliza el mismo carrito por camino rápido
				res_2 = self.client.post(
					reverse("carritos:sumar_producto"),
					{"cart_key": str(self.variante.id)},
				)
				self.assertEqual(res_2.status_code, 302)
				self.assertEqual(mock_get_cart.call_count, 2)
				self.assertEqual(mock_lock.call_count, 1)

		self.assertEqual(Carrito.objects.filter(cliente=self.cliente, activo=True).count(), 1)
		self.assertEqual(
			CarritoItem.objects.get(carrito_id=carrito_id_1, variante=self.variante).cantidad,
			2,
		)

		# Administrador: no crea carrito
		admin_user = User.objects.create_superuser(username="98989898", email="adm_sumar@test.com", password="testpass123")
		self.client.force_login(admin_user)
		res_adm = self.client.post(
			reverse("carritos:sumar_producto"),
			{"cart_key": str(self.variante.id)},
			follow=True,
		)
		self.assertEqual(res_adm.status_code, 200)
		self.assertTrue(any("Los administradores no tienen carrito." in str(m) for m in res_adm.context["messages"]))
		self.assertEqual(Carrito.objects.filter(activo=True).count(), 1)

		# Invitado: opera en sesión sin bloquear Cliente ni crear Carrito autenticado
		self.client.logout()
		with patch.object(Cliente.objects, "select_for_update", wraps=Cliente.objects.select_for_update) as mock_lock_inv:
			res_inv = self.client.post(
				reverse("carritos:sumar_producto"),
				{"cart_key": str(self.variante.id)},
			)
			self.assertEqual(res_inv.status_code, 302)
			mock_lock_inv.assert_not_called()
		self.assertEqual(self.client.session.get("carrito", {}).get(str(self.variante.id)), 1)

	def test_crear_pago_y_pago_exitoso_no_llaman_get_or_create_cart_dentro_de_atomic(self):
		# M-01: verificar que ni crear_pago/_crear_pago ni _pago_exitoso_desde_carrito invocan
		# get_or_create_cart() dentro de un bloque transaction.atomic() propio (evita ReadView viejo en MySQL).
		import pedidos.views as pedidos_views

		self.client.force_login(self.user)
		profundidades_llamada = []
		profundidad_base = len(connection.savepoint_ids)

		def spy_get_cart(*args, **kwargs):
			profundidades_llamada.append(len(connection.savepoint_ids))
			return get_or_create_cart(*args, **kwargs)

		# 1) crear_pago: get_or_create_cart se llama una sola vez (antes de transaction.atomic)
		with patch.object(pedidos_views, "get_or_create_cart", side_effect=spy_get_cart) as mock_gc:
			res_cp = self.client.post(reverse("pedidos:crear_pago"), {})
		self.assertEqual(res_cp.status_code, 302)
		self.assertEqual(mock_gc.call_count, 1)
		self.assertEqual(profundidades_llamada, [profundidad_base])

		# 2) _pago_exitoso_desde_carrito: get_or_create_cart corre ANTES del @transaction.atomic de procesamiento
		profundidades_llamada.clear()
		profundidad_dentro_atomic = []
		refrescar_original = pedidos_views.refrescar_precios_carrito

		def spy_refrescar(*args, **kwargs):
			# Ya dentro del @transaction.atomic de _procesar_pago_exitoso_desde_carrito: savepoint_ids aumenta en 1
			profundidad_dentro_atomic.append(len(connection.savepoint_ids))
			return refrescar_original(*args, **kwargs)

		rf = RequestFactory()
		req = rf.get("/pedidos/pago-exitoso/")
		req.user = self.user
		req.session = self.client.session
		from django.contrib.messages.storage.fallback import FallbackStorage
		req._messages = FallbackStorage(req)

		with patch.object(pedidos_views, "get_or_create_cart", side_effect=spy_get_cart):
			with patch.object(pedidos_views, "refrescar_precios_carrito", side_effect=spy_refrescar):
				res_pe = pedidos_views._pago_exitoso_desde_carrito(req, {"payment_id": None, "detalle": {}})
		self.assertEqual(res_pe.status_code, 302)
		self.assertEqual(profundidades_llamada, [profundidad_base])
		self.assertEqual(profundidad_dentro_atomic, [profundidad_base + 1])

	def test_medio01_pago_exitoso_legacy_con_carrito_vencido_idempotencia_y_propiedad(self):
		# MEDIO-01: _pago_exitoso_desde_carrito() debe usar vaciar_vencido=False para no perder
		# un pago ya aprobado cuando el carrito venció, manteniendo idempotencia (tanto por carrito
		# inactivo en retorno simultáneo como por payment_id duplicado en retorno tardío), propiedad
		# y sin extender el vencimiento si el pago no fue aprobado.
		from django.contrib.messages.storage.fallback import FallbackStorage
		from pedidos.models import Pago
		import pedidos.views as pedidos_views

		self.variante.stock = 5
		self.variante.save(update_fields=["stock"])
		expira_vieja = timezone.now() - timedelta(hours=2)
		carrito_vencido = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=expira_vieja,
		)
		CarritoItem.objects.create(
			carrito=carrito_vencido,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)

		rf = RequestFactory()
		self.client.force_login(self.user)
		session = self.client.session
		session["mp_external_reference"] = "carrito_legacy_medio01"
		session["metodo_entrega"] = "local"
		session.save()

		mercado_pago_aprobado = {
			"payment_id": "mp_pay_medio01",
			"cuotas": 1,
			"costos_comercio": None,
			"neto": None,
			"cargos_cliente": None,
			"otros_descuentos": None,
			"detalle": {
				"status": "approved",
				"external_reference": "carrito_legacy_medio01",
				"currency_id": "ARS",
				"transaction_amount": 10.00,
			},
		}

		def nueva_req():
			req = rf.get("/pedidos/pago-exitoso/")
			req.user = self.user
			req.session = self.client.session
			req._messages = FallbackStorage(req)
			return req

		# 1) Pago aprobado con carrito vencido: crea el pedido y el pago, descuenta stock y desactiva el carrito
		with patch.object(pedidos_views, "enviar_emails_pago_mercado_pago"):
			res_ok = pedidos_views._pago_exitoso_desde_carrito(nueva_req(), mercado_pago_aprobado)
		self.assertEqual(res_ok.status_code, 302)
		self.assertIn("/pedidos/estado/", res_ok.url)
		pedido_creado = Pedido.objects.get(cliente=self.cliente, estado="aceptado")
		self.assertTrue(pedido_creado.stock_descontado)
		self.assertEqual(Pago.objects.filter(mercado_pago_payment_id="mp_pay_medio01").count(), 1)
		self.variante.refresh_from_db()
		self.assertEqual(self.variante.stock, 4)
		carrito_vencido.refresh_from_db()
		self.assertFalse(carrito_vencido.activo)
		self.assertFalse(carrito_vencido.items.exists())

		# 2A) Idempotencia — retorno repetido sobre el MISMO carrito ya desactivado (activo=False):
		#     se agregan datos válidos de pago/referencia e incluso un ítem en ese carrito inactivo para
		#     garantizar que el corte ocurra exclusivamente por el filtro `activo=True` bajo lock.
		CarritoItem.objects.create(
			carrito=carrito_vencido,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)
		session = self.client.session
		session["mp_external_reference"] = "carrito_legacy_medio01_2a"
		session["metodo_entrega"] = "local"
		session.save()
		mercado_pago_inactivo = {
			"payment_id": "mp_pay_medio01_2a",
			"cuotas": 1,
			"costos_comercio": None,
			"neto": None,
			"cargos_cliente": None,
			"otros_descuentos": None,
			"detalle": {
				"status": "approved",
				"external_reference": "carrito_legacy_medio01_2a",
				"currency_id": "ARS",
				"transaction_amount": 10.00,
			},
		}
		with patch.object(pedidos_views, "enviar_emails_pago_mercado_pago"):
			with patch.object(
				pedidos_views, "refrescar_precios_carrito", wraps=pedidos_views.refrescar_precios_carrito
			) as mock_refrescar_inactivo:
				res_inactivo = pedidos_views._procesar_pago_exitoso_desde_carrito(
					nueva_req(), mercado_pago_inactivo, carrito_vencido
				)
		self.assertEqual(res_inactivo.status_code, 302)
		self.assertEqual(res_inactivo.url, reverse("pedidos:checkout"))
		mock_refrescar_inactivo.assert_not_called()
		self.assertEqual(Pedido.objects.filter(cliente=self.cliente).count(), 1)
		self.assertFalse(Pago.objects.filter(mercado_pago_payment_id="mp_pay_medio01_2a").exists())
		self.variante.refresh_from_db()
		self.assertEqual(self.variante.stock, 4)

		# 2B) Idempotencia — retorno tardío con un carrito NUEVO, activo y con ítems válidos reutilizando
		#     el mismo payment_id ya registrado: debe pasar todas las validaciones previas y cortar en
		#     la verificación de pago duplicado sin crear otro Pedido/Pago ni descontar stock.
		carrito_nuevo = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		CarritoItem.objects.create(
			carrito=carrito_nuevo,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)
		session = self.client.session
		session["mp_external_reference"] = "carrito_legacy_medio01"
		session["metodo_entrega"] = "local"
		session.save()
		req_tardio = nueva_req()
		with patch.object(pedidos_views, "enviar_emails_pago_mercado_pago"):
			res_tardio = pedidos_views._pago_exitoso_desde_carrito(req_tardio, mercado_pago_aprobado)
		self.assertEqual(res_tardio.status_code, 302)
		self.assertEqual(res_tardio.url, reverse("pedidos:checkout"))
		mensajes_tardio = [str(m) for m in req_tardio._messages]
		self.assertTrue(any("Este pago ya fue registrado." in m for m in mensajes_tardio))
		self.assertEqual(Pedido.objects.filter(cliente=self.cliente).count(), 1)
		self.assertEqual(Pago.objects.filter(mercado_pago_payment_id="mp_pay_medio01").count(), 1)
		self.variante.refresh_from_db()
		self.assertEqual(self.variante.stock, 4)
		carrito_nuevo.refresh_from_db()
		self.assertTrue(carrito_nuevo.activo)
		self.assertEqual(carrito_nuevo.items.count(), 1)

		# 3) Pago NO aprobado con carrito vencido: no crea pedido y NO extiende ni reactiva expires_at
		Carrito.objects.filter(cliente=self.cliente, activo=True).update(activo=False)
		expira_vieja_2 = timezone.now() - timedelta(hours=3)
		carrito_vencido_2 = Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=expira_vieja_2,
		)
		CarritoItem.objects.create(
			carrito=carrito_vencido_2,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)
		session = self.client.session
		session["mp_external_reference"] = "carrito_legacy_rechazado"
		session["metodo_entrega"] = "local"
		session.save()

		mercado_pago_rechazado = {
			"payment_id": "mp_pay_rechazado",
			"cuotas": 1,
			"detalle": {
				"status": "rejected",
				"external_reference": "carrito_legacy_rechazado",
				"currency_id": "ARS",
				"transaction_amount": 10.00,
			},
		}
		res_rech = pedidos_views._pago_exitoso_desde_carrito(nueva_req(), mercado_pago_rechazado)
		self.assertEqual(res_rech.status_code, 302)
		self.assertEqual(res_rech.url, reverse("pedidos:checkout"))
		self.assertEqual(Pedido.objects.filter(cliente=self.cliente).count(), 1)
		self.assertFalse(Pago.objects.filter(mercado_pago_payment_id="mp_pay_rechazado").exists())
		carrito_vencido_2.refresh_from_db()
		self.assertEqual(carrito_vencido_2.expires_at, expira_vieja_2)

		# 4) Propiedad del carrito: un carrito AJENO activo, con ítem válido, referencia coincidente,
		#    importe válido y payment_id nuevo debe rechazarse específicamente en la comprobación de
		#    propiedad (sin crear Pedido/Pago, sin descontar stock y sin alterar el carrito ajeno).
		otro_user = User.objects.create_user(username="44556677", password="testpass123")
		otro_cliente = Cliente.objects.create(user=otro_user, dni="44556677", telefono="2215551111")
		carrito_ajeno = Carrito.objects.create(
			cliente=otro_cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)
		CarritoItem.objects.create(
			carrito=carrito_ajeno,
			variante=self.variante,
			cantidad=1,
			precio_unitario=Decimal("10.00"),
			precio_total=Decimal("10.00"),
		)
		session = self.client.session
		session["mp_external_reference"] = "carrito_legacy_ajeno"
		session["metodo_entrega"] = "local"
		session.save()
		mercado_pago_ajeno = {
			"payment_id": "mp_pay_ajeno_nuevo",
			"cuotas": 1,
			"costos_comercio": None,
			"neto": None,
			"cargos_cliente": None,
			"otros_descuentos": None,
			"detalle": {
				"status": "approved",
				"external_reference": "carrito_legacy_ajeno",
				"currency_id": "ARS",
				"transaction_amount": 10.00,
			},
		}
		with patch.object(pedidos_views, "enviar_emails_pago_mercado_pago"):
			with patch.object(
				pedidos_views, "refrescar_precios_carrito", wraps=pedidos_views.refrescar_precios_carrito
			) as mock_refrescar_ajeno:
				res_ajeno = pedidos_views._procesar_pago_exitoso_desde_carrito(
					nueva_req(), mercado_pago_ajeno, carrito_ajeno
				)
		self.assertEqual(res_ajeno.status_code, 302)
		self.assertEqual(res_ajeno.url, reverse("pedidos:checkout"))
		mock_refrescar_ajeno.assert_not_called()
		self.assertEqual(Pedido.objects.filter(cliente=otro_cliente).count(), 0)
		self.assertEqual(Pedido.objects.filter(cliente=self.cliente).count(), 1)
		self.assertFalse(Pago.objects.filter(mercado_pago_payment_id="mp_pay_ajeno_nuevo").exists())
		self.variante.refresh_from_db()
		self.assertEqual(self.variante.stock, 4)
		carrito_ajeno.refresh_from_db()
		self.assertTrue(carrito_ajeno.activo)
		self.assertEqual(carrito_ajeno.items.count(), 1)

	def test_medio02_orden_bloqueos_cliente_antes_que_carrito_en_crear_pago_y_pago_exitoso(self):
		# MEDIO-02: verificar en el código que crear_pago() y _procesar_pago_exitoso_desde_carrito()
		# adquieren select_for_update sobre Cliente(pk) ANTES que sobre Carrito(pk), alineándose con
		# vincular_carrito_con_usuario() (nota: prueba el orden de consultas, no concurrencia MySQL real).
		from django.contrib.messages.storage.fallback import FallbackStorage
		import pedidos.views as pedidos_views

		self.client.force_login(self.user)
		Carrito.objects.create(
			cliente=self.cliente,
			activo=True,
			expires_at=timezone.now() + timedelta(minutes=30),
		)

		orden_locks = []
		orig_cliente_lock = Cliente.objects.select_for_update
		orig_carrito_lock = Carrito.objects.select_for_update

		def spy_cliente_lock(*args, **kwargs):
			orden_locks.append("cliente")
			return orig_cliente_lock(*args, **kwargs)

		def spy_carrito_lock(*args, **kwargs):
			orden_locks.append("carrito")
			return orig_carrito_lock(*args, **kwargs)

		# 1) crear_pago: Cliente(pk) -> Carrito(pk)
		with patch.object(Cliente.objects, "select_for_update", side_effect=spy_cliente_lock):
			with patch.object(Carrito.objects, "select_for_update", side_effect=spy_carrito_lock):
				res_cp = self.client.post(reverse("pedidos:crear_pago"), {})
		self.assertEqual(res_cp.status_code, 302)
		self.assertEqual(orden_locks, ["cliente", "carrito"])

		# 2) _pago_exitoso_desde_carrito: Cliente(pk) -> Carrito(pk)
		orden_locks.clear()
		rf = RequestFactory()
		req = rf.get("/pedidos/pago-exitoso/")
		req.user = self.user
		req.session = self.client.session
		req._messages = FallbackStorage(req)

		with patch.object(Cliente.objects, "select_for_update", side_effect=spy_cliente_lock):
			with patch.object(Carrito.objects, "select_for_update", side_effect=spy_carrito_lock):
				res_pe = pedidos_views._pago_exitoso_desde_carrito(req, {"payment_id": None, "detalle": {}})
		self.assertEqual(res_pe.status_code, 302)
		self.assertEqual(orden_locks, ["cliente", "carrito"])

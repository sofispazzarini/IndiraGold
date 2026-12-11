from decimal import Decimal
from io import BytesIO
import hashlib
import tempfile
from unittest.mock import patch
from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from carritos.models import Carrito, CarritoItem
from config.seguridad import url_segura
from pedidos.tests import DatosStockMixin
from productos.models import ImagenProducto, Producto, Subcategoria
from productos.views import validar_imagen_producto
from users.forms import RegistroUsuarioForm


@override_settings(SECURE_SSL_REDIRECT=True, CSRF_COOKIE_SECURE=True, SESSION_COOKIE_SECURE=True)
class CsrfProduccionTests(DatosStockMixin, TestCase):
    def setUp(self):
        self.crear_datos()

    def navegador(self, host):
        return Client(enforce_csrf_checks=True, HTTP_HOST=host)

    def test_http_redirige_antes_de_servir_formularios_en_ambos_dominios(self):
        for host in ('indiragold.com.ar', 'www.indiragold.com.ar'):
            for ruta in ('/', '/users/login/', '/users/registro/', '/pedidos/checkout/'):
                with self.subTest(host=host, ruta=ruta):
                    response = self.navegador(host).get(ruta + '?next=1')
                    self.assertEqual(response.status_code, 301)
                    self.assertEqual(response['Location'], f'https://{host}{ruta}?next=1')

    def test_login_https_con_cookie_y_token_funciona_sin_trusted_origins(self):
        for host in ('indiragold.com.ar', 'www.indiragold.com.ar'):
            client = self.navegador(host)
            response = client.get('/users/login/', secure=True)
            self.assertTrue(response.cookies['csrftoken']['secure'])
            self.assertEqual(response.cookies['csrftoken']['samesite'], 'Lax')
            self.assertIn('no-store', response['Cache-Control'])
            token = client.cookies['csrftoken'].value
            with override_settings(CSRF_TRUSTED_ORIGINS=[]):
                response = client.post('/users/login/', {
                    'username': self.cliente_a.user.username, 'password': 'x', 'csrfmiddlewaretoken': token,
                }, secure=True, HTTP_ORIGIN=f'https://{host}')
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response.cookies['sessionid']['secure'])
            self.assertNotEqual(client.cookies['csrftoken'].value, token)

    def test_falta_cookie_token_antiguo_y_origen_ajeno_se_rechazan(self):
        host = 'www.indiragold.com.ar'
        rutas = ('/users/login/', '/users/registro/', '/users/confirmar-direccion/',
                 '/users/verificar-codigo-email/', '/carritos/agregar/', '/pedidos/crear-pago/')
        for ruta in rutas:
            with self.subTest(ruta=ruta):
                client = self.navegador(host)
                response = client.post(ruta, secure=True, HTTP_ORIGIN=f'https://{host}')
                self.assertEqual(response.status_code, 403)
        client = self.navegador(host)
        client.get('/users/login/', secure=True)
        token = client.cookies['csrftoken'].value
        self.assertEqual(client.post('/users/login/', {'csrfmiddlewaretoken': 'a' * 32},
                                    secure=True, HTTP_ORIGIN=f'https://{host}').status_code, 403)
        self.assertEqual(client.post('/users/login/', {'csrfmiddlewaretoken': token},
                                    secure=True, HTTP_ORIGIN='https://evil.example').status_code, 403)

    def test_carrito_ajax_y_checkout_con_csrf_real(self):
        host = 'www.indiragold.com.ar'
        client = self.navegador(host)
        client.get('/', secure=True)
        token = client.cookies['csrftoken'].value
        response = client.post('/carritos/agregar/', {'variante_id': self.remera_m.pk, 'cantidad': 1},
                               secure=True, HTTP_ORIGIN=f'https://{host}', HTTP_X_CSRFTOKEN=token,
                               HTTP_X_REQUESTED_WITH='XMLHttpRequest')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(client.session.get('carrito'))
        client.post('/users/login/', {'username': self.cliente_a.user.username, 'password': 'x',
                                     'csrfmiddlewaretoken': token}, secure=True, HTTP_ORIGIN=f'https://{host}')
        response = client.get('/pedidos/checkout/', secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'csrfmiddlewaretoken')

    def test_registro_verificacion_tiene_csrf_y_conserva_sesion(self):
        host = 'www.indiragold.com.ar'
        client = self.navegador(host)
        response = client.get('/users/registro/', secure=True)
        self.assertContains(response, 'csrfmiddlewaretoken')
        session = client.session
        session['codigo_verificacion'] = '123456'
        session['codigo_verificacion_expira'] = int(timezone.now().timestamp()) + 600
        session.save()
        url = reverse('users:verificar_codigo_email')
        response = client.post(url, {'codigo': '123456'}, secure=True, HTTP_ORIGIN=f'https://{host}')
        self.assertEqual(response.status_code, 403)
        response = client.post(url, {'codigo': '123456'}, secure=True, HTTP_ORIGIN=f'https://{host}',
                               HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value)
        self.assertTrue(response.json()['success'])
        self.assertTrue(client.session['email_verificado'])

    @override_settings(SECURE_PROXY_SSL_HEADER=('HTTP_X_FORWARDED_PROTO', 'https'))
    def test_proxy_configurado_no_crea_bucle_de_redireccion(self):
        response = self.navegador('www.indiragold.com.ar').get('/users/login/', HTTP_X_FORWARDED_PROTO='https')
        self.assertEqual(response.status_code, 200)


class SeguridadPrioridadUnoTests(DatosStockMixin, TestCase):
    def setUp(self):
        self.crear_datos()

    def _imagen_png_valida(self, nombre='foto.png'):
        buffer = BytesIO()
        Image.new('RGB', (20, 20), color=(200, 100, 50)).save(buffer, format='PNG')
        return SimpleUploadedFile(nombre, buffer.getvalue(), content_type='image/png')

    def test_eliminar_item_carrito_exige_post_y_rechaza_open_redirect(self):
        client = self.cliente_logueado(self.cliente_a)
        carrito = Carrito.objects.create(cliente=self.cliente_a, activo=True)
        item = CarritoItem.objects.create(
            carrito=carrito,
            variante=self.remera_m,
            cantidad=1,
            precio_unitario=self.remera.precio,
            precio_total=self.remera.precio,
        )
        url = reverse('pedidos:eliminar_item_carrito', args=[self.remera_m.pk])

        # GET no debe poder eliminar ítems (protección contra CSRF por GET)
        res_get = client.get(url)
        self.assertEqual(res_get.status_code, 405)
        self.assertTrue(CarritoItem.objects.filter(pk=item.pk).exists())

        # POST con next externo debe redirigir al fallback interno (checkout), nunca afuera
        res_post = client.post(url, {'item_id': item.pk, 'next': 'https://evil.example/robo'})
        self.assertEqual(res_post.status_code, 302)
        self.assertEqual(res_post.url, reverse('pedidos:checkout'))
        self.assertFalse(CarritoItem.objects.filter(pk=item.pk).exists())

    def test_registro_conserva_validacion_contrasena_sin_restricciones_adicionales(self):
        datos_base = {
            'nombre': 'Lucia',
            'apellido': 'Gomez',
            'email': 'lucia@example.com',
            'dni': '35123456',
            'telefono': '2215551234',
            'etiqueta': 'Casa',
            'calle': 'Calle 7',
            'numero': '123',
            'ciudad': 'La Plata',
            'provincia': 'Buenos Aires',
            'codigo_postal': '1900',
            'referencia': '',
        }
        # El registro conserva el comportamiento previo: acepta cualquier contraseña si coincide,
        # sin aplicar los validadores de complejidad de AUTH_PASSWORD_VALIDATORS.
        for clave in ('1234', '35123456', 'password', '12345678', 'IndiraSegura2026!'):
            with self.subTest(clave=clave):
                form = RegistroUsuarioForm({**datos_base, 'password1': clave, 'password2': clave})
                self.assertTrue(form.is_valid(), form.errors)

        # Sigue exigiendo que ambas contraseñas coincidan.
        form_distintas = RegistroUsuarioForm({**datos_base, 'password1': '1234', 'password2': '5678'})
        self.assertFalse(form_distintas.is_valid())
        self.assertIn('Las contraseñas no coinciden.', form_distintas.non_field_errors())

        # Flujo HTTP completo de POST /users/registro/ con contraseña simple funciona como antes.
        with patch('users.views.send_mail') as mock_mail:
            res = self.client.post(
                reverse('users:registro'),
                {**datos_base, 'password1': '1234', 'password2': '1234'},
            )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['show_verification_modal'])
        mock_mail.assert_called_once()
        self.assertIn('registro_data', self.client.session)
        self.assertIn('codigo_verificacion', self.client.session)

    def test_codigo_verificacion_exige_post_expira_y_tiene_limite_de_intentos(self):
        url = reverse('users:verificar_codigo_email')
        self.assertEqual(self.client.get(url).status_code, 405)

        # Código vencido
        session = self.client.session
        session['codigo_verificacion'] = '654321'
        session['codigo_verificacion_expira'] = int(timezone.now().timestamp()) - 10
        session['codigo_verificacion_intentos'] = 0
        session.save()
        res_exp = self.client.post(url, {'codigo': '654321'})
        self.assertFalse(res_exp.json()['success'])
        self.assertNotIn('codigo_verificacion', self.client.session)

        # Límite de intentos (5 fallos invalidan el código)
        session = self.client.session
        session['codigo_verificacion'] = '654321'
        session['codigo_verificacion_expira'] = int(timezone.now().timestamp()) + 600
        session['codigo_verificacion_intentos'] = 0
        session.save()
        for _ in range(5):
            res_fail = self.client.post(url, {'codigo': '000000'})
            self.assertFalse(res_fail.json()['success'])
        res_bloqueado = self.client.post(url, {'codigo': '654321'})
        self.assertFalse(res_bloqueado.json()['success'])
        self.assertFalse(self.client.session.get('email_verificado', False))

    def test_galeria_producto_rechaza_archivo_no_imagen_y_exceso_de_fotos(self):
        subcat = Subcategoria.objects.create(nombre='Remeras', categoria=self.categoria, activa=True)
        self.remera.subcategoria = subcat
        self.remera.save(update_fields=['subcategoria'])
        admin_client = self.admin_logueado()

        svg_falso = SimpleUploadedFile('malo.jpg', b'<svg><script>alert(1)</script></svg>', content_type='image/jpeg')
        res = admin_client.post(
            reverse('productos:editar_producto', args=[self.remera.pk]),
            {
                'codigo': self.remera.codigo,
                'nombre': self.remera.nombre,
                'tipo': self.remera.tipo,
                'tela': self.remera.tela,
                'precio': '1000.00',
                'stock': '0',
                'proveedor': self.proveedor.pk,
                'tamano_paquete': 'mediano',
                'activo': 'on',
                'fotos_galeria': [svg_falso],
            },
        )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(ImagenProducto.objects.filter(producto=self.remera).count(), 0)

        # Subir 6 fotos en edición debe ser rechazado por límite servidor (máx 5)
        seis_fotos = [self._imagen_png_valida(f'f{i}.png') for i in range(6)]
        res_cap = admin_client.post(
            reverse('productos:editar_producto', args=[self.remera.pk]),
            {
                'codigo': self.remera.codigo,
                'nombre': self.remera.nombre,
                'tipo': self.remera.tipo,
                'tela': self.remera.tela,
                'precio': '1000.00',
                'stock': '0',
                'proveedor': self.proveedor.pk,
                'tamano_paquete': 'mediano',
                'activo': 'on',
                'fotos_galeria': seis_fotos,
            },
        )
        self.assertEqual(res_cap.status_code, 200)
        self.assertEqual(ImagenProducto.objects.filter(producto=self.remera).count(), 0)

    def _imagen_formato(self, fmt, nombre, content_type, animated=False):
        buf = BytesIO()
        frame1 = Image.new('RGB', (40, 40), color=(210, 90, 40))
        if animated:
            frame2 = Image.new('RGB', (40, 40), color=(40, 90, 210))
            frame1.save(buf, format=fmt, save_all=True, append_images=[frame2], duration=100, loop=0)
        else:
            frame1.save(buf, format=fmt)
        return SimpleUploadedFile(nombre, buf.getvalue(), content_type=content_type)

    def _jpeg_truncado(self, nombre='truncado.jpg'):
        buf = BytesIO()
        # Imagen con textura para asegurar múltiples bloques JPEG y que truncar a la mitad falle en load()
        img = Image.new('RGB', (200, 200))
        pixels = img.load()
        for x in range(200):
            for y in range(200):
                pixels[x, y] = ((x * 7) % 256, (y * 13) % 256, ((x + y) * 5) % 256)
        img.save(buf, format='JPEG', quality=95)
        raw = buf.getvalue()
        return SimpleUploadedFile(nombre, raw[: len(raw) // 2], content_type='image/jpeg')

    def _payload_producto_base(self, nombre='Producto Nuevo'):
        return {
            'nombre': nombre,
            'tipo': 'Remera',
            'tela': 'Algodón',
            'precio': '1500.00',
            'stock': '0',
            'proveedor': self.proveedor.pk,
            'tamano_paquete': 'mediano',
            'activo': 'on',
        }

    def test_validacion_imagenes_en_alta_y_edicion_incluyendo_imagen_tecnica(self):
        subcat = Subcategoria.objects.create(nombre='Remeras H04', categoria=self.categoria, activa=True)
        self.remera.subcategoria = subcat
        self.remera.save(update_fields=['subcategoria'])
        admin_client = self.admin_logueado()

        with tempfile.TemporaryDirectory() as media_tmp, override_settings(MEDIA_ROOT=media_tmp):
            # 1) Formatos válidos JPG, PNG y WEBP aceptados tanto en alta como en edición (galería + esquema)
            for fmt, ext, mime in (
                ('JPEG', 'ok.jpg', 'image/jpeg'),
                ('PNG', 'ok.png', 'image/png'),
                ('WEBP', 'ok.webp', 'image/webp'),
            ):
                with self.subTest(caso='alta_valida', fmt=fmt):
                    res_alta = admin_client.post(
                        reverse('productos:agregar_producto', args=[subcat.pk]),
                        {
                            **self._payload_producto_base(f'Alta {fmt}'),
                            'imagenes': [self._imagen_formato(fmt, f'gal_{ext}', mime)],
                            'imagen_tecnica': self._imagen_formato(fmt, f'esq_{ext}', mime),
                        },
                    )
                    self.assertEqual(res_alta.status_code, 302)
                    prod_creado = Producto.objects.get(nombre=f'Alta {fmt}')
                    self.assertEqual(prod_creado.imagenes.count(), 1)
                    self.assertTrue(bool(prod_creado.imagen_tecnica))

            # 2) Edición acepta JPG/PNG/WEBP válidos en imagen_tecnica y galería
            res_edit_ok = admin_client.post(
                reverse('productos:editar_producto', args=[self.remera.pk]),
                {
                    **self._payload_producto_base(self.remera.nombre),
                    'codigo': self.remera.codigo,
                    'fotos_galeria': [self._imagen_formato('WEBP', 'edit.webp', 'image/webp')],
                    'imagen_tecnica': self._imagen_formato('PNG', 'edit_esq.png', 'image/png'),
                },
            )
            self.assertEqual(res_edit_ok.status_code, 302)
            self.remera.refresh_from_db()
            self.assertEqual(self.remera.imagenes.count(), 1)
            self.assertTrue(bool(self.remera.imagen_tecnica))
            esquema_previo = self.remera.imagen_tecnica.name

            # 3) GIF, BMP, truncado y animados (WebP y APNG) rechazados en galería e imagen_tecnica (alta y edición)
            invalidos = [
                ('gif', lambda: self._imagen_formato('GIF', 'malo.gif', 'image/gif')),
                ('bmp', lambda: self._imagen_formato('BMP', 'malo.bmp', 'image/bmp')),
                ('truncado', lambda: self._jpeg_truncado()),
                ('webp_animado', lambda: self._imagen_formato('WEBP', 'anim.webp', 'image/webp', animated=True)),
                ('apng_animado', lambda: self._imagen_formato('PNG', 'anim.png', 'image/png', animated=True)),
            ]
            for etiqueta, fabrica in invalidos:
                with self.subTest(caso='rechazo_directo', tipo=etiqueta):
                    self.assertIsNotNone(validar_imagen_producto(fabrica()))

                with self.subTest(caso='alta_imagen_tecnica', tipo=etiqueta):
                    antes = Producto.objects.count()
                    res = admin_client.post(
                        reverse('productos:agregar_producto', args=[subcat.pk]),
                        {**self._payload_producto_base(f'Malo {etiqueta}'), 'imagen_tecnica': fabrica()},
                    )
                    self.assertEqual(res.status_code, 200)
                    self.assertEqual(Producto.objects.count(), antes)

                with self.subTest(caso='edicion_imagen_tecnica', tipo=etiqueta):
                    res = admin_client.post(
                        reverse('productos:editar_producto', args=[self.remera.pk]),
                        {
                            **self._payload_producto_base(self.remera.nombre),
                            'codigo': self.remera.codigo,
                            'imagen_tecnica': fabrica(),
                        },
                    )
                    self.assertEqual(res.status_code, 200)
                    self.remera.refresh_from_db()
                    # La imagen histórica ya guardada no se rompe ni se sobreescribe
                    self.assertEqual(self.remera.imagen_tecnica.name, esquema_previo)

            # 4) Archivo > 15 MB rechazado sin necesidad de crear un PNG real gigante
            grande = self._imagen_formato('PNG', 'grande.png', 'image/png')
            grande.size = 16 * 1024 * 1024
            self.assertIsNotNone(validar_imagen_producto(grande))

            # 5) Exceso de cantidad (>5) se corta ANTES de invocar validar_imagen_producto
            seis_archivos = [self._imagen_png_valida(f'lim_{i}.png') for i in range(6)]
            with patch('productos.views.validar_imagen_producto') as mock_validar:
                res_lim = admin_client.post(
                    reverse('productos:agregar_producto', args=[subcat.pk]),
                    {**self._payload_producto_base('Exceso Fotos'), 'imagenes': seis_archivos},
                )
                self.assertEqual(res_lim.status_code, 200)
                mock_validar.assert_not_called()

    def test_login_no_bloquea_tras_intentos_fallidos_y_no_filtra_datos_en_respuesta_ni_logs(self):
        url = reverse('users:login')
        admin_user = User.objects.create_superuser(
            username='admin_sin_bloqueo',
            email='admin_sin_bloqueo@test.com',
            password='ClaveAdminValida2026!',
        )
        dni_cliente = self.cliente_a.user.username
        dni_inexistente = '99887766'
        clave_erronea = 'ClaveErroneaSecreta123!'

        # 1) 25 intentos fallidos consecutivos de clienta y 25 de administradora: nunca HTTP 429
        for _ in range(25):
            res_cli = self.client.post(url, {'username': dni_cliente, 'password': clave_erronea})
            self.assertEqual(res_cli.status_code, 200)
            self.assertNotEqual(res_cli.status_code, 429)
            self.assertEqual(res_cli.context['error'], 'DNI o contraseña incorrectos.')

        for _ in range(25):
            res_adm = self.client.post(url, {'username': admin_user.username, 'password': clave_erronea})
            self.assertEqual(res_adm.status_code, 200)
            self.assertNotEqual(res_adm.status_code, 429)
            self.assertEqual(res_adm.context['error'], 'DNI o contraseña incorrectos.')

        # 2) Inmediatamente después, tanto clienta como administradora ingresan con sus credenciales válidas
        res_cli_ok = self.client.post(url, {'username': dni_cliente, 'password': 'x'})
        self.assertEqual(res_cli_ok.status_code, 302)
        self.assertTrue(res_cli_ok.wsgi_request.user.is_authenticated)
        self.client.logout()

        res_adm_ok = self.client.post(url, {'username': admin_user.username, 'password': 'ClaveAdminValida2026!'})
        self.assertEqual(res_adm_ok.status_code, 302)
        self.assertTrue(res_adm_ok.wsgi_request.user.is_authenticated)
        self.client.logout()

        # 3) DNI existente e inexistente reciben exactamente el mismo código y mensaje ante error
        res_existente = self.client.post(url, {'username': dni_cliente, 'password': clave_erronea})
        res_inexistente = self.client.post(url, {'username': dni_inexistente, 'password': clave_erronea})
        self.assertEqual(res_existente.status_code, 200)
        self.assertEqual(res_inexistente.status_code, 200)
        self.assertEqual(res_existente.context['error'], 'DNI o contraseña incorrectos.')
        self.assertEqual(res_inexistente.context['error'], res_existente.context['error'])

        # 4) Los logs registran un evento genérico sin DNI (completo ni parcial), sin contraseña ni hash del DNI
        hash_dni = hashlib.sha256(dni_cliente.encode('utf-8')).hexdigest()
        with self.assertLogs('users.views', level='WARNING') as captured:
            res_log = self.client.post(url, {'username': dni_cliente, 'password': clave_erronea})
            self.assertEqual(res_log.status_code, 200)
        self.assertEqual(len(captured.output), 1)
        registro_log = captured.output[0]
        self.assertIn('Intento de inicio de sesión fallido', registro_log)
        self.assertNotIn(dni_cliente, registro_log)
        self.assertNotIn(dni_cliente[:4], registro_log)
        self.assertNotIn(dni_cliente[-4:], registro_log)
        self.assertNotIn(clave_erronea, registro_log)
        self.assertNotIn(hash_dni[:8], registro_log)

    def test_codigo_verificacion_un_solo_uso_y_fail_closed_sin_expiracion(self):
        url = reverse('users:verificar_codigo_email')

        # Fail-closed: si falta codigo_verificacion_expira en sesión, se rechaza y limpia
        session = self.client.session
        session['codigo_verificacion'] = '654321'
        session.pop('codigo_verificacion_expira', None)
        session.save()
        res_sin_exp = self.client.post(url, {'codigo': '654321'})
        self.assertFalse(res_sin_exp.json()['success'])
        self.assertFalse(self.client.session.get('email_verificado', False))
        self.assertNotIn('codigo_verificacion', self.client.session)

        # Un solo uso: tras validar bien, el código se invalida y no puede reutilizarse
        session = self.client.session
        session['codigo_verificacion'] = '654321'
        session['codigo_verificacion_expira'] = int(timezone.now().timestamp()) + 600
        session['codigo_verificacion_intentos'] = 0
        session.save()
        res_ok = self.client.post(url, {'codigo': '654321'})
        self.assertTrue(res_ok.json()['success'])
        self.assertTrue(self.client.session.get('email_verificado'))
        self.assertNotIn('codigo_verificacion', self.client.session)
        self.assertNotIn('codigo_verificacion_expira', self.client.session)

        res_reuso = self.client.post(url, {'codigo': '654321'})
        self.assertFalse(res_reuso.json()['success'])

    def test_url_segura_rechaza_vectores_peligrosos_y_espacios(self):
        rf = RequestFactory()
        req_https = rf.get('/', secure=True, HTTP_HOST='www.indiragold.com.ar')
        fallback = '/fallback/'

        for vector in (
            '',
            '   ',
            'https://evil.example/phish',
            '//evil.example/phish',
            '///evil.example/phish',
            '\\\\evil.example\\phish',
            'javascript:alert(1)',
            'http://www.indiragold.com.ar/pedidos/checkout/',
        ):
            with self.subTest(vector=vector):
                self.assertEqual(url_segura(req_https, vector, fallback), fallback)

        self.assertEqual(
            url_segura(req_https, '  /pedidos/checkout/  ', fallback),
            '/pedidos/checkout/',
        )

    def test_editar_producto_historico_con_mas_de_cinco_fotos_y_limite_solo_en_nuevas_cargas(self):
        # D-05a: el tope de 5 fotos solo debe bloquear si se suben fotos nuevas
        subcat = Subcategoria.objects.create(nombre='Remeras D05a', categoria=self.categoria, activa=True)
        self.remera.subcategoria = subcat
        self.remera.save(update_fields=['subcategoria'])
        admin_client = self.admin_logueado()

        with tempfile.TemporaryDirectory() as media_tmp, override_settings(MEDIA_ROOT=media_tmp):
            # 1) Producto histórico con 6 fotos existentes: editar precio sin subir fotos nuevas debe guardar
            for i in range(6):
                ImagenProducto.objects.create(
                    producto=self.remera,
                    imagen=self._imagen_png_valida(f'hist_{i}.png'),
                )
            self.assertEqual(self.remera.imagenes.count(), 6)

            res_hist = admin_client.post(
                reverse('productos:editar_producto', args=[self.remera.pk]),
                {
                    **self._payload_producto_base(self.remera.nombre),
                    'codigo': self.remera.codigo,
                    'precio': '2500.00',
                },
            )
            self.assertEqual(res_hist.status_code, 302)
            self.remera.refresh_from_db()
            self.assertEqual(self.remera.precio, Decimal('2500.00'))
            self.assertEqual(self.remera.imagenes.count(), 6)

            # 2) Producto con 3 fotos existentes + 3 nuevas (=6 > 5): debe rechazar la operación
            self.remera.imagenes.all().delete()
            for i in range(3):
                ImagenProducto.objects.create(
                    producto=self.remera,
                    imagen=self._imagen_png_valida(f'tres_{i}.png'),
                )
            res_3_mas_3 = admin_client.post(
                reverse('productos:editar_producto', args=[self.remera.pk]),
                {
                    **self._payload_producto_base(self.remera.nombre),
                    'codigo': self.remera.codigo,
                    'precio': '2600.00',
                    'fotos_galeria': [self._imagen_png_valida(f'nueva_{i}.png') for i in range(3)],
                },
            )
            self.assertEqual(res_3_mas_3.status_code, 200)
            self.assertEqual(self.remera.imagenes.count(), 3)

            # 3) Producto con 4 fotos existentes + 1 nueva (=5): debe permitirla y guardar
            ImagenProducto.objects.create(
                producto=self.remera,
                imagen=self._imagen_png_valida('cuarta.png'),
            )
            self.assertEqual(self.remera.imagenes.count(), 4)
            res_4_mas_1 = admin_client.post(
                reverse('productos:editar_producto', args=[self.remera.pk]),
                {
                    **self._payload_producto_base(self.remera.nombre),
                    'codigo': self.remera.codigo,
                    'precio': '2700.00',
                    'fotos_galeria': [self._imagen_png_valida('quinta.png')],
                },
            )
            self.assertEqual(res_4_mas_1.status_code, 302)
            self.remera.refresh_from_db()
            self.assertEqual(self.remera.precio, Decimal('2700.00'))
            self.assertEqual(self.remera.imagenes.count(), 5)

    def test_confirmar_direccion_bloquea_usuario_autenticado_y_login_limpia_datos_registro(self):
        # A-02: una usuaria autenticada A no puede ejecutar confirmar_direccion con datos pendientes
        # de registro para B (no crea B ni transfiere el carrito de A), login limpia las claves
        # temporales de registro sin romper la fusión del carrito invitado, y el registro anónimo funciona.
        from django.contrib.auth.hashers import make_password
        from users.models import Cliente, Direccion

        datos_registro_b = {
            'nombre': 'Camila',
            'apellido': 'Perez',
            'email': 'camila.b@example.com',
            'dni': '33445566',
            'telefono': '2215556677',
            'etiqueta': 'Casa',
            'calle': 'Calle 12',
            'numero': '456',
            'ciudad': 'La Plata',
            'provincia': 'Buenos Aires',
            'codigo_postal': '1900',
            'referencia': '',
            'password_hash': make_password('IndiraSegura2026!'),
        }
        payload_mapa = {
            'ubicacion_origen': Direccion.UBICACION_AUTOMATICA,
            'latitud': '-34.921450',
            'longitud': '-57.954530',
        }

        # 1) Usuaria A autenticada con producto en carrito + registro pendiente de B en sesión:
        #    confirmar_direccion (GET y POST) debe redirigir a la cuenta de A, sin crear B ni tocar el carrito.
        client_a = self.cliente_logueado(self.cliente_a)
        client_a.post(
            reverse('carritos:agregar_producto'),
            {'variante_id': self.remera_m.pk, 'cantidad': 1},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        session_a = client_a.session
        session_a['registro_data'] = datos_registro_b
        session_a['email_verificado'] = True
        session_a.save()

        res_get = client_a.get(reverse('users:confirmar_direccion'))
        self.assertEqual(res_get.status_code, 302)
        self.assertEqual(res_get.url, reverse('users:dashboard_cliente'))

        res_post = client_a.post(reverse('users:confirmar_direccion'), payload_mapa)
        self.assertEqual(res_post.status_code, 302)
        self.assertEqual(res_post.url, reverse('users:dashboard_cliente'))
        self.assertFalse(User.objects.filter(username='33445566').exists())
        self.assertEqual(res_post.wsgi_request.user, self.cliente_a.user)
        self.assertTrue(CarritoItem.objects.filter(carrito__cliente=self.cliente_a, variante=self.remera_m).exists())

        # 2) Invitada con registro pendiente + producto en carrito inicia sesión como A:
        #    login limpia las claves temporales de registro y conserva la fusión legítima del carrito invitado.
        CarritoItem.objects.filter(carrito__cliente=self.cliente_a).delete()
        anon_client = Client()
        anon_client.post(
            reverse('carritos:agregar_producto'),
            {'variante_id': self.remera_m.pk, 'cantidad': 1},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        session_inv = anon_client.session
        session_inv['registro_data'] = datos_registro_b
        session_inv['codigo_verificacion'] = '654321'
        session_inv['codigo_verificacion_expira'] = int(timezone.now().timestamp()) + 600
        session_inv['codigo_verificacion_intentos'] = 1
        session_inv['email_verificado'] = True
        session_inv.save()

        res_login = anon_client.post(
            reverse('users:login'),
            {'username': self.cliente_a.user.username, 'password': 'x'},
        )
        self.assertEqual(res_login.status_code, 302)
        self.assertEqual(res_login.url, reverse('pedidos:checkout'))
        for clave in (
            'registro_data',
            'codigo_verificacion',
            'codigo_verificacion_expira',
            'codigo_verificacion_intentos',
            'email_verificado',
        ):
            self.assertNotIn(clave, anon_client.session)
        self.assertTrue(
            CarritoItem.objects.filter(carrito__cliente=self.cliente_a, variante=self.remera_m, cantidad=1).exists()
        )

        # 3) Flujo normal de registro anónimo y confirmación de dirección sigue funcionando + fusiona carrito invitado
        reg_client = Client()
        reg_client.post(
            reverse('carritos:agregar_producto'),
            {'variante_id': self.remera_m.pk, 'cantidad': 1},
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        session_reg = reg_client.session
        session_reg['registro_data'] = datos_registro_b
        session_reg['email_verificado'] = True
        session_reg.save()

        res_confirm = reg_client.post(reverse('users:confirmar_direccion'), payload_mapa)
        self.assertEqual(res_confirm.status_code, 302)
        self.assertEqual(res_confirm.url, reverse('pedidos:checkout'))
        user_b = User.objects.get(username='33445566')
        cliente_b = Cliente.objects.get(user=user_b)
        self.assertTrue(CarritoItem.objects.filter(carrito__cliente=cliente_b, variante=self.remera_m, cantidad=1).exists())
        self.assertNotIn('registro_data', reg_client.session)
        self.assertNotIn('email_verificado', reg_client.session)

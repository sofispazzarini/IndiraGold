from django.contrib.auth import logout
from django.urls import reverse
from django.http import HttpResponseRedirect
from django.contrib.auth.views import PasswordChangeView
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from config.permisos import admin_required
from config.seguridad import url_segura
import logging
import secrets
from decimal import Decimal, InvalidOperation
from django.core.mail import send_mail
from django.utils import timezone
from django.conf import settings
from config.contacto import whatsapp_numero_visible
from django.shortcuts import render, redirect, get_object_or_404
from django.utils.http import url_has_allowed_host_and_scheme
from django.contrib.auth.hashers import make_password
from django.contrib.auth import authenticate, login as auth_login
from .forms import (
    RegistroUsuarioForm, capitalizar_texto, normalizar_provincia, normalizar_email, email_en_uso,
    validar_nombre_persona, validar_telefono, PROVINCIAS,
)
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from .models import Cliente, Direccion, direcciones_sin_duplicados
from django.db.models import Q
from django.db import IntegrityError
from django.contrib.auth.models import User
from .forms_manual import RegistroManualClienteForm, EditarClienteForm, NuevaDireccionForm
from django.views.decorators.http import require_POST
from django.http import JsonResponse
from django.contrib.auth.decorators import user_passes_test
from carritos.utils import (
    SESSION_CART_COLORS_KEY,
    SESSION_CART_STARTED_AT_KEY,
    expire_cart_if_needed,
    get_or_create_cart,
    vincular_carrito_con_usuario,
)

logger = logging.getLogger(__name__)

CODIGO_EMAIL_TTL_SEGUNDOS = 15 * 60
CODIGO_EMAIL_MAX_INTENTOS = 5


# --- LOGOUT VIEW ---
def logout_view(request):
    # Solo por POST (con CSRF): un link o una imagen de otra página no puede cerrar la sesión
    if request.method != 'POST':
        return redirect(reverse('home:home'))
    # NO borramos el carrito de la BD - persiste hasta que expire o se compre
    # Solo limpiamos la sesión
    if 'carrito' in request.session:
        del request.session['carrito']
    if SESSION_CART_COLORS_KEY in request.session:
        del request.session[SESSION_CART_COLORS_KEY]
    if SESSION_CART_STARTED_AT_KEY in request.session:
        del request.session[SESSION_CART_STARTED_AT_KEY]
    request.session.modified = True
    logout(request)
    return redirect(reverse('home:home'))
# Vista personalizada para cambio de contraseña con mensaje de éxito en la misma página
class CustomPasswordChangeView(PasswordChangeView):
    template_name = 'users/password_change.html'
    success_url = '/users/password_change/'

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, '¡Tu contraseña se cambió correctamente!')
        return response
# Vista dashboard para cliente normal

@login_required
def dashboard_cliente(request):
    from pedidos.models import Pedido
    es_cliente_recurrente = False
    try:
        cliente = request.user.cliente
        es_cliente_recurrente = Pedido.objects.filter(cliente=cliente).exists()
    except:
        pass
    return render(request, 'users/dashboard_cliente.html', {
        'es_cliente_recurrente': es_cliente_recurrente
    })


FORMATOS_FOTO_PERFIL = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}


def procesar_foto_perfil(archivo):
    """Valida la foto de perfil (imagen JPG/PNG/WEBP real, sin SVG, hasta FOTO_PERFIL_MAX_MB) y la
    achica a 600 px. Devuelve (archivo_listo, None) o (None, mensaje_de_error)."""
    from io import BytesIO
    from django.core.files.base import ContentFile
    from PIL import Image, UnidentifiedImageError

    maximo_mb = settings.FOTO_PERFIL_MAX_MB
    if archivo.size > maximo_mb * 1024 * 1024:
        return None, f'La foto no puede pesar más de {maximo_mb:g} MB.'
    try:
        imagen = Image.open(archivo)
        imagen.verify()
        archivo.seek(0)
        imagen = Image.open(archivo)
        formato = imagen.format
        imagen.load()
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return None, 'La foto tiene que ser una imagen JPG, PNG o WEBP.'
    if formato not in FORMATOS_FOTO_PERFIL:
        return None, 'La foto tiene que ser una imagen JPG, PNG o WEBP.'

    # Se guarda achicada: el avatar se muestra chico en todo el sitio
    imagen.thumbnail((600, 600))
    if formato == 'JPEG' and imagen.mode not in ('RGB', 'L'):
        imagen = imagen.convert('RGB')
    salida = BytesIO()
    imagen.save(salida, format=formato, quality=88)
    extension = FORMATOS_FOTO_PERFIL[formato]
    return ContentFile(salida.getvalue(), name=f'perfil.{extension}'), None


@login_required
def perfil(request):
    cliente = request.user.cliente
    mensaje = None
    mensaje_tipo = None
    # Si falla la edición de una dirección, el error se muestra en ese mismo formulario (abierto)
    edit_form = None
    edit_direccion_id = None

    if request.method == 'POST':
        if 'eliminar_direccion_cliente' in request.POST:
            direccion = get_object_or_404(Direccion, pk=request.POST.get('eliminar_direccion_cliente'), cliente=cliente)
            direccion.delete()
            mensaje = 'Dirección eliminada correctamente.'
            mensaje_tipo = 'success'
            direccion_form = NuevaDireccionForm(initial={'cliente': cliente})
        elif 'editar_direccion_cliente' in request.POST:
            direccion = get_object_or_404(Direccion, pk=request.POST.get('editar_direccion_cliente'), cliente=cliente)
            edit_form = NuevaDireccionForm(request.POST, instance=direccion, initial={'cliente': cliente})
            if edit_form.is_valid():
                edit_form.save()
                mensaje = 'Dirección actualizada correctamente.'
                mensaje_tipo = 'success'
                edit_form = None
            else:
                mensaje = 'Revisá los datos de la dirección.'
                mensaje_tipo = 'danger'
                edit_direccion_id = direccion.pk
            direccion_form = NuevaDireccionForm(initial={'cliente': cliente})
        elif 'agregar_direccion_cliente' in request.POST:
            direccion_form = NuevaDireccionForm(request.POST, initial={'cliente': cliente})
            if direccion_form.is_valid():
                direccion = direccion_form.save(commit=False)
                direccion.cliente = cliente
                direccion.save()
                mensaje = 'Dirección agregada correctamente.'
                mensaje_tipo = 'success'
                direccion_form = NuevaDireccionForm(initial={'cliente': cliente})
            else:
                mensaje = 'Revisá los datos de la dirección.'
                mensaje_tipo = 'danger'
        else:
            # Se valida todo antes de tocar el usuario: si hay un error no se guarda nada y la
            # pantalla sigue mostrando los datos guardados (QA-082)
            errores = []
            try:
                nombre = validar_nombre_persona(request.POST.get('nombre'), 'nombre')
            except ValidationError as error:
                errores += error.messages
            try:
                apellido = validar_nombre_persona(request.POST.get('apellido'), 'apellido')
            except ValidationError as error:
                errores += error.messages
            try:
                telefono = validar_telefono(request.POST.get('telefono'))
            except ValidationError as error:
                errores += error.messages

            email = normalizar_email(request.POST.get('email'))
            try:
                validate_email(email)
                if len(email) > 254:
                    raise ValidationError('')
            except ValidationError:
                errores.append('Ingresá un email válido.')
            else:
                if email != request.user.email and email_en_uso(email, excluir_user_id=request.user.pk):
                    errores.append('Ya existe otro usuario con este correo electrónico.')

            foto_nueva = None
            if 'foto_perfil' in request.FILES:
                foto_nueva, error_foto = procesar_foto_perfil(request.FILES['foto_perfil'])
                if error_foto:
                    errores.append(error_foto)

            if errores:
                mensaje = ' '.join(errores)
                mensaje_tipo = 'danger'
            else:
                request.user.first_name = nombre
                request.user.last_name = apellido
                request.user.email = email
                cliente.telefono = telefono
                if foto_nueva:
                    cliente.foto_perfil = foto_nueva
                if 'eliminar_foto' in request.POST:
                    cliente.foto_perfil.delete(save=False)
                    cliente.foto_perfil = None
                request.user.save()
                cliente.save()
                mensaje = 'Perfil actualizado correctamente.'
                mensaje_tipo = 'success'
            direccion_form = NuevaDireccionForm(initial={'cliente': cliente})
    else:
        direccion_form = NuevaDireccionForm(initial={'cliente': cliente})

    direcciones = list(cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero'))
    if edit_form is not None and edit_direccion_id:
        # La dirección que falló se muestra con lo que escribió el cliente, no con lo guardado
        for direccion in direcciones:
            if direccion.pk == edit_direccion_id:
                direccion.refresh_from_db()
                for campo in ('etiqueta', 'calle', 'numero', 'ciudad', 'provincia', 'codigo_postal', 'referencia'):
                    setattr(direccion, campo, edit_form.data.get(campo, getattr(direccion, campo)))

    return render(request, 'users/perfil.html', {
        'cliente': cliente,
        'direcciones': direcciones,
        'direccion_form': direccion_form,
        'mensaje': mensaje,
        'mensaje_tipo': mensaje_tipo,
        'edit_form': edit_form,
        'edit_direccion_id': edit_direccion_id,
        'foto_perfil_max_mb': f'{settings.FOTO_PERFIL_MAX_MB:g}',
    })


@admin_required
def dashboard_admin(request):
    from productos.models import Categoria, Producto
    from pedidos.models import Pedido
    from django.db.models import Sum

    # El admin también tiene Cliente: no se cuenta como clienta
    total_clientes = Cliente.objects.filter(user__is_superuser=False).count()
    total_categorias = Categoria.objects.count()
    total_productos = Producto.objects.filter(archivado=False).count()
    pedidos_activos = Pedido.objects.exclude(estado__in=['entregado', 'cancelado', 'vencido']).count()

    # Pedidos por estado
    pedidos_pendientes = Pedido.objects.filter(estado='pendiente').count()
    pedidos_aceptados = Pedido.objects.filter(estado='aceptado').count()
    pedidos_en_preparacion = Pedido.objects.filter(estado='en_preparacion').count()
    pedidos_enviados = Pedido.objects.filter(estado='enviado').count()

    # Deudas activas: mismas que en Gestión de deudas (pedidos confirmados y ventas presenciales)
    from pedidos.views import deudas_pendientes
    deudas = deudas_pendientes()
    pedidos_con_deuda = deudas[:10]
    total_deudas = sum(deuda['pendiente'] for deuda in deudas)
    cantidad_deudas = len(deudas)

    # Actividad reciente: últimos pedidos, ventas presenciales, clientas y productos nuevos
    from django.utils.html import format_html
    from django.utils.timesince import timesince
    from pedidos.models import VentaLocal
    from pedidos.templatetags.moneda import pesos

    def nombre_cliente(cliente):
        if cliente and cliente.user:
            return f'{cliente.user.first_name} {cliente.user.last_name}'.strip() or cliente.user.username
        return 'Sin cliente'

    eventos = []
    for pedido in Pedido.objects.select_related('cliente__user').order_by('-created_at')[:6]:
        cerrado = pedido.estado in ('cancelado', 'rechazado', 'vencido')
        eventos.append((pedido.created_at, {
            'tipo': 'cancelled' if cerrado else 'new-order',
            'icono': 'x-circle' if cerrado else 'bag-check',
            'texto': format_html('Pedido <strong>#{}</strong> de {} · {}', pedido.id, nombre_cliente(pedido.cliente), pedido.get_estado_display()),
        }))
    for venta in VentaLocal.objects.filter(eliminada=False).select_related('cliente__user').order_by('-created_at')[:6]:
        eventos.append((venta.created_at, {
            'tipo': 'new-order',
            'icono': 'shop',
            'texto': format_html('Venta presencial <strong>#{}</strong> a {} · {}', venta.id, nombre_cliente(venta.cliente), pesos(venta.total)),
        }))
    for cliente in Cliente.objects.select_related('user').filter(user__is_superuser=False).order_by('-user__date_joined')[:6]:
        eventos.append((cliente.user.date_joined, {
            'tipo': 'new-client',
            'icono': 'person-plus',
            'texto': format_html('Nueva clienta: <strong>{}</strong>', nombre_cliente(cliente)),
        }))
    for producto in Producto.objects.filter(archivado=False).order_by('-created_at')[:6]:
        eventos.append((producto.created_at, {
            'tipo': 'new-product',
            'icono': 'box-seam',
            'texto': format_html('Producto nuevo: <strong>{}</strong>', producto.nombre),
        }))
    eventos.sort(key=lambda evento: evento[0], reverse=True)
    actividades_recientes = [
        dict(evento, tiempo=f"hace {timesince(fecha).split(',')[0]}")
        for fecha, evento in eventos[:8]
    ]

    context = {
        'total_clientes': total_clientes,
        'total_categorias': total_categorias,
        'total_productos': total_productos,
        'pedidos_activos': pedidos_activos,
        'pedidos_pendientes': pedidos_pendientes,
        'pedidos_aceptados': pedidos_aceptados,
        'pedidos_en_preparacion': pedidos_en_preparacion,
        'pedidos_enviados': pedidos_enviados,
        'pedidos_con_deuda': pedidos_con_deuda,
        'total_deudas': total_deudas,
        'cantidad_deudas': cantidad_deudas,
        'actividades_recientes': actividades_recientes,
    }
    return render(request, 'users/dashboard_admin.html', context)
# Vista para listado y búsqueda de clientes (solo admin)
@admin_required
def listado_clientes(request):
    query = request.GET.get('q', '').strip()
    clientes = Cliente.objects.select_related('user').filter(user__is_superuser=False)
    if query:
        clientes = clientes.filter(
            Q(dni__icontains=query) |
            Q(user__email__icontains=query)
        )
    return render(request, 'users/listado_clientes.html', {'clientes': clientes})
# Vista para agregar nueva dirección a un cliente (solo admin)
@admin_required
def agregar_direccion(request, cliente_id):
    cliente = get_object_or_404(Cliente, pk=cliente_id)
    direcciones = direcciones_sin_duplicados(cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero'))
    mensaje = None
    if request.method == 'POST':
        form = NuevaDireccionForm(request.POST, initial={'cliente': cliente})
        if form.is_valid():
            # Verificar si ya existe una dirección igual usando el método del modelo
            etiqueta = form.cleaned_data.get('etiqueta', '')
            calle = form.cleaned_data.get('calle', '')
            numero = form.cleaned_data.get('numero', '')
            ciudad = form.cleaned_data.get('ciudad', '')
            provincia = form.cleaned_data.get('provincia', '')
            codigo_postal = form.cleaned_data.get('codigo_postal', '')
            referencia = form.cleaned_data.get('referencia', '')

            clave = Direccion.clave_unica(etiqueta, calle, numero, ciudad, provincia, codigo_postal, referencia)
            existe = any(d.clave_normalizada == clave for d in cliente.direcciones.all())

            if existe:
                mensaje = 'Ya existe una dirección igual para este cliente.'
            else:
                direccion = form.save(commit=False)
                direccion.cliente = cliente
                direccion.save()
                mensaje = 'Dirección agregada correctamente.'
                form = NuevaDireccionForm(initial={'cliente': cliente})  # Limpiar formulario
                direcciones = direcciones_sin_duplicados(cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero'))  # Actualizar lista
        else:
            mensaje = 'Por favor revisa los datos ingresados.'
    else:
        form = NuevaDireccionForm(initial={'cliente': cliente})
    return render(request, 'users/agregar_direccion.html', {'form': form, 'cliente': cliente, 'mensaje': mensaje, 'direcciones': direcciones})
# Vista para editar cliente (solo admin)
@admin_required
def editar_cliente(request, cliente_id):
    cliente = get_object_or_404(Cliente.objects.select_related('user'), pk=cliente_id)
    user = cliente.user
    mensaje = None
    if request.method == 'POST':
        form = EditarClienteForm(request.POST, instance=cliente, user_instance=user)
        if form.is_valid():
            # Actualizar datos del user y cliente
            # "Nombre completo": la última palabra va al apellido (así no se duplica al mostrarlo)
            nombre_completo = ' '.join(form.cleaned_data['nombre'].split())
            if ' ' in nombre_completo:
                user.first_name, user.last_name = nombre_completo.rsplit(' ', 1)
            else:
                user.first_name, user.last_name = nombre_completo, ''
            user.email = form.cleaned_data['email']
            user.save()
            cliente.telefono = form.cleaned_data['telefono']
            # El DNI no se edita (es el usuario de login): se deja el que tiene
            cliente.save()
            mensaje = 'Datos actualizados correctamente.'
        else:
            mensaje = 'Por favor revisa los datos ingresados.'
    else:
        form = EditarClienteForm(instance=cliente, user_instance=user)
    return render(request, 'users/editar_cliente.html', {'form': form, 'cliente': cliente, 'mensaje': mensaje})


def _html_codigo_verificacion(codigo):
    return f"""
    <div style="margin:0;padding:32px 0;background:#f7f1e8;font-family:Arial,Helvetica,sans-serif;color:#1f1915;">
      <div style="max-width:560px;margin:0 auto;background:#fffdf9;border:1px solid #eadcc6;border-radius:18px;overflow:hidden;">
        <div style="padding:28px 30px 20px;text-align:center;border-bottom:1px solid #eadcc6;">
          <div style="font-family:Georgia,serif;font-size:30px;color:#b88a18;letter-spacing:.5px;">IndiraGold</div>
          <div style="margin-top:6px;font-size:11px;letter-spacing:4px;text-transform:uppercase;color:#8b7769;">Verificacion de cuenta</div>
        </div>
        <div style="padding:30px;">
          <h1 style="margin:0 0 12px;font-family:Georgia,serif;font-size:28px;line-height:1.2;color:#111;">Tu codigo de verificacion</h1>
          <p style="margin:0 0 22px;font-size:15px;line-height:1.6;color:#6f6259;">
            Usalo para confirmar tu correo y terminar el registro de tu cuenta.
          </p>
          <div style="margin:24px 0;padding:20px;text-align:center;background:#fff7dc;border:1px solid #e6c766;border-radius:14px;">
            <div style="font-size:36px;line-height:1;font-weight:700;letter-spacing:10px;color:#7a0030;">{codigo}</div>
          </div>
          <p style="margin:22px 0 0;font-size:13px;line-height:1.5;color:#8b7769;">
            Si no solicitaste este registro, podes ignorar este mensaje.
          </p>
        </div>
      </div>
    </div>
    """


def registro(request):
    if request.user.is_authenticated:
        return ir_a_mi_cuenta(request.user)
    error = None
    show_verification_modal = False
    initial_data = request.session.get('registro_data')

    if request.method == 'POST':
        form = RegistroUsuarioForm(request.POST)
        if form.is_valid():
            dni = form.cleaned_data.get('dni')
            email = form.cleaned_data.get('email')
            if (
                User.objects.filter(username=dni).exists()
                or Cliente.objects.filter(dni=dni).exists()
                or email_en_uso(email)
            ):
                error = 'Ya existe una cuenta registrada con estos datos (DNI o correo electrónico).'
            else:
                # Generar código de verificación criptográficamente seguro con vencimiento y límite de intentos
                codigo = f'{secrets.randbelow(900000) + 100000}'
                # Guardar datos y código en sesión
                # La contraseña no queda en claro en la sesión (tabla django_session): solo su hash
                datos_sesion = dict(form.cleaned_data)
                datos_sesion['password_hash'] = make_password(datos_sesion.pop('password1'))
                datos_sesion.pop('password2', None)
                request.session['registro_data'] = datos_sesion
                request.session['codigo_verificacion'] = codigo
                request.session['codigo_verificacion_expira'] = int(timezone.now().timestamp()) + CODIGO_EMAIL_TTL_SEGUNDOS
                request.session['codigo_verificacion_intentos'] = 0
                request.session['email_verificado'] = False
                # Enviar email (si falla, se avisa y el formulario conserva lo cargado)
                try:
                    send_mail(
                        'Código de verificación Indira Gold',
                        f'Tu código de verificación es: {codigo}',
                        settings.DEFAULT_FROM_EMAIL,
                        [email],
                        fail_silently=False,
                        html_message=_html_codigo_verificacion(codigo),
                    )
                except Exception:
                    request.session.pop('codigo_verificacion', None)
                    request.session.pop('codigo_verificacion_expira', None)
                    request.session.pop('codigo_verificacion_intentos', None)
                    error = (
                        'No pudimos enviarte el código de verificación por mail. '
                        'Revisá que el correo esté bien escrito e intentá de nuevo en unos minutos.'
                    )
                else:
                    show_verification_modal = True
        else:
            # La lista de errores del form ya se muestra en la caja "Revisá estos datos"
            error = None
    else:
        if initial_data:
            form = RegistroUsuarioForm(initial=initial_data)
        else:
            form = RegistroUsuarioForm()
        # Vuelve de Confirmar dirección sin haber verificado el mail: se reabre el modal del código
        error = request.session.pop('registro_error', None)
        if error and request.session.get('codigo_verificacion'):
            show_verification_modal = True
    return render(request, 'users/registro.html', {
        'form': form,
        'error': error,
        'show_verification_modal': show_verification_modal
    })



@require_POST
def verificar_codigo_email(request):
    codigo_usuario = (request.POST.get('codigo') or '').strip()
    codigo_sesion = request.session.get('codigo_verificacion')
    if not codigo_usuario:
        return JsonResponse({'success': False, 'error': 'Ingresá el código que te enviamos por mail.'})
    if not codigo_sesion:
        return JsonResponse({'success': False, 'error': 'El código venció o no existe. Solicitá uno nuevo.'})

    expira = request.session.get('codigo_verificacion_expira')
    try:
        expira_ts = int(expira) if expira is not None else None
    except (TypeError, ValueError):
        expira_ts = None
    # Fail-closed: si falta la fecha de vencimiento o ya venció, invalidar el código
    if expira_ts is None or int(timezone.now().timestamp()) > expira_ts:
        for clave in ('codigo_verificacion', 'codigo_verificacion_expira', 'codigo_verificacion_intentos'):
            request.session.pop(clave, None)
        return JsonResponse({'success': False, 'error': 'El código venció. Volvé a solicitar uno nuevo.'})

    intentos = int(request.session.get('codigo_verificacion_intentos') or 0)
    if intentos >= CODIGO_EMAIL_MAX_INTENTOS:
        for clave in ('codigo_verificacion', 'codigo_verificacion_expira', 'codigo_verificacion_intentos'):
            request.session.pop(clave, None)
        return JsonResponse({'success': False, 'error': 'Superaste los intentos permitidos. Solicitá un código nuevo.'})

    if secrets.compare_digest(codigo_usuario, str(codigo_sesion)):
        request.session['email_verificado'] = True
        for clave in ('codigo_verificacion', 'codigo_verificacion_expira', 'codigo_verificacion_intentos'):
            request.session.pop(clave, None)
        return JsonResponse({'success': True})

    intentos += 1
    request.session['codigo_verificacion_intentos'] = intentos
    if intentos >= CODIGO_EMAIL_MAX_INTENTOS:
        for clave in ('codigo_verificacion', 'codigo_verificacion_expira', 'codigo_verificacion_intentos'):
            request.session.pop(clave, None)
        return JsonResponse({'success': False, 'error': 'Superaste los intentos permitidos. Solicitá un código nuevo.'})
    return JsonResponse({'success': False, 'error': 'Código incorrecto'})


def leer_ubicacion_confirmada(post):
    """Ubicación del marcador que el usuario confirmó en el mapa, o None si falta o no es válida.
    "automatica": el mapa encontró la calle, la altura y la localidad exactas.
    "manual": el usuario ubicó o movió el marcador y marcó la confirmación."""
    origen = post.get('ubicacion_origen', '')
    if origen not in (Direccion.UBICACION_AUTOMATICA, Direccion.UBICACION_MANUAL):
        return None
    if origen == Direccion.UBICACION_MANUAL and post.get('confirmo_ubicacion') != '1':
        return None
    try:
        latitud = Decimal(post.get('latitud', '')).quantize(Decimal('0.000001'))
        longitud = Decimal(post.get('longitud', '')).quantize(Decimal('0.000001'))
    except (InvalidOperation, TypeError, ValueError):
        return None
    # Dentro de Argentina (continental e Islas Malvinas / Tierra del Fuego)
    if not (Decimal('-56') <= latitud <= Decimal('-21') and Decimal('-74') <= longitud <= Decimal('-53')):
        return None
    return {'latitud': latitud, 'longitud': longitud, 'origen': origen}


def confirmar_direccion(request):
    if request.user.is_authenticated:
        return ir_a_mi_cuenta(request.user)
    data = request.session.get("registro_data")

    if not data:
        return redirect("users:registro")

    # Sin el código de verificación del email no se puede terminar el registro
    if not request.session.get("email_verificado"):
        request.session["registro_error"] = "Ingresá el código que te enviamos por mail para verificar tu correo."
        return redirect("users:registro")

    # Si POST con campos de dirección: actualizar sesión y devolver JSON
    if request.method == "POST" and all(k in request.POST for k in ["etiqueta", "calle", "numero", "ciudad", "provincia", "codigo_postal"]):
        # Se valida en el modal (antes el error recién aparecía al confirmar, con texto técnico)
        codigo_postal = request.POST.get('codigo_postal', '').strip()
        if not codigo_postal.isdigit() or len(codigo_postal) != 4:
            return JsonResponse({'success': False, 'error': 'El código postal debe tener 4 números.'})
        if not any(valor == normalizar_provincia(request.POST.get('provincia', '')) for valor, _ in PROVINCIAS if valor):
            return JsonResponse({'success': False, 'error': 'Elegí una provincia de la lista.'})
        if not all(request.POST.get(k, '').strip() for k in ["etiqueta", "calle", "numero", "ciudad"]):
            return JsonResponse({'success': False, 'error': 'Completá etiqueta, calle, altura y ciudad.'})
        data['etiqueta'] = capitalizar_texto(request.POST.get('etiqueta', data.get('etiqueta')))
        data['calle'] = capitalizar_texto(request.POST.get('calle', data.get('calle')))
        data['numero'] = request.POST.get('numero', data.get('numero'))
        data['ciudad'] = capitalizar_texto(request.POST.get('ciudad', data.get('ciudad')))
        data['provincia'] = normalizar_provincia(request.POST.get('provincia', data.get('provincia')))
        data['codigo_postal'] = request.POST.get('codigo_postal', data.get('codigo_postal'))
        data['referencia'] = capitalizar_texto(request.POST.get('referencia', data.get('referencia', '')))
        request.session['registro_data'] = data
        return JsonResponse({'success': True})

    # Confirmación final de dirección (POST sin campos de dirección)
    elif request.method == "POST":
        # Sin una ubicación confirmada en el mapa no se crea la cuenta (no se inventan coordenadas)
        ubicacion = leer_ubicacion_confirmada(request.POST)
        if ubicacion is None:
            request.session["confirmar_direccion_error"] = "Confirmá la ubicación en el mapa antes de terminar el registro: ubicá el marcador en tu domicilio y marcá la confirmación."
            return redirect("users:confirmar_direccion")
        form = RegistroUsuarioForm(data, password_hash=data.get("password_hash"))
        if form.is_valid():
            try:
                cliente = form.save(ubicacion=ubicacion)
            except IntegrityError:
                request.session["confirmar_direccion_error"] = "Ya existe una cuenta con ese DNI o correo. Iniciá sesión con tu DNI o volvé al registro con otros datos."
                return redirect("users:confirmar_direccion")
            for clave in (
                "registro_data",
                "codigo_verificacion",
                "codigo_verificacion_expira",
                "codigo_verificacion_intentos",
                "email_verificado",
            ):
                request.session.pop(clave, None)
            # Cuenta creada: entra directo, con aviso (antes caía en el login vacío sin ningún mensaje)
            expire_cart_if_needed(request.session)
            carrito_temporal = request.session.get('carrito', {})
            colores_temporales = request.session.get(SESSION_CART_COLORS_KEY, {})
            sesion_anterior = request.session.session_key
            auth_login(request, cliente.user, backend='django.contrib.auth.backends.ModelBackend')
            from carritos.utils import vincular_carrito_con_usuario
            vincular_carrito_con_usuario(
                request,
                session_id_previo=sesion_anterior,
                carrito_sesion=carrito_temporal,
                colores_sesion=colores_temporales,
            )
            messages.success(request, f'¡Listo, {cliente.user.first_name}! Tu cuenta está creada. Para entrar la próxima vez usá tu DNI y tu contraseña.')
            carrito_actual = get_or_create_cart(request)
            if carrito_actual and carrito_actual.items.exists():
                return redirect("pedidos:checkout")
            return redirect("home:home")
        # Redirect (no render) para que recargar la página no reenvíe la confirmación
        request.session["confirmar_direccion_error"] = "No pudimos confirmar la dirección. Revisá los datos e intentá de nuevo."
        return redirect("users:confirmar_direccion")

    # Render normal (con el error de la confirmación anterior, si hubo)
    error = request.session.pop("confirmar_direccion_error", None)
    if error:
        form = RegistroUsuarioForm(data, password_hash=data.get("password_hash"))
        form.is_valid()
    else:
        form = RegistroUsuarioForm(initial=data)
    return render(request, "users/confirmar_direccion.html", {"data": data, "form": form, "error": error})

def home(request):
    return redirect('home:home')

# users/views.py

def ir_a_mi_cuenta(user):
    return redirect('users:dashboard_admin' if user.is_superuser else 'users:dashboard_cliente')


def login_view(request):
    error = None
    # Ya logueado: no se vuelve a mostrar el login (va a la página pedida o a su panel)
    if request.user.is_authenticated and request.method == 'GET':
        next_url = url_segura(request, request.GET.get('next'), None)
        if next_url:
            return redirect(next_url)
        return ir_a_mi_cuenta(request.user)
    if request.method == 'POST':
        # Sin espacios ni puntos (el autocompletado del celular suele agregar un espacio al final)
        dni = (request.POST.get('username') or '').strip().replace('.', '')
        password = request.POST.get('password')

        user = authenticate(request, username=dni, password=password)
        if user is not None:
            # Si ya había otra cuenta autenticada en este navegador, no heredar ni fusionar su sesión
            if request.user.is_authenticated:
                carrito_temporal = {}
                colores_temporales = {}
                old_session_key = None
            else:
                expire_cart_if_needed(request.session)
                carrito_temporal = request.session.get('carrito', {})
                colores_temporales = request.session.get(SESSION_CART_COLORS_KEY, {})
                old_session_key = request.session.session_key

            auth_login(request, user) # Django rota o limpia la sesión acá
            for clave in (
                'registro_data',
                'codigo_verificacion',
                'codigo_verificacion_expira',
                'codigo_verificacion_intentos',
                'email_verificado',
            ):
                request.session.pop(clave, None)

            # Vincular carrito de invitado con usuario (ANTES de cualquier redirect)
            vincular_carrito_con_usuario(
                request,
                session_id_previo=old_session_key,
                carrito_sesion=carrito_temporal,
                colores_sesion=colores_temporales,
            )

            # Si vino de una página que pedía login (?next=), vuelve ahí (solo URLs de este sitio)
            next_url = url_segura(request, request.POST.get('next') or request.GET.get('next'), None)
            if next_url:
                return redirect(next_url)

            # REDIRECCIÓN INTELIGENTE (usa el carrito real resultante en BD, nunca la sesión previa)
            if user.is_superuser:
                return redirect('users:dashboard_admin')
            if user.is_staff:
                return redirect('home:home')

            carrito = get_or_create_cart(request)
            if carrito and carrito.items.exists():
                return redirect('pedidos:checkout')
            return redirect('users:dashboard_cliente')

        else:
            logger.warning('Intento de inicio de sesión fallido.')
            error = 'DNI o contraseña incorrectos.'
            
    return render(request, 'users/login.html', {'error': error})
# Vista para registro manual de cliente (solo admin)
@admin_required
def registro_manual_cliente(request):
    
    mensaje = None
    if request.method == 'POST':
        form = RegistroManualClienteForm(request.POST)
        if form.is_valid():
            dni = form.cleaned_data['dni']
            nombre = form.cleaned_data['nombre']
            apellido = form.cleaned_data['apellido']
            email = form.cleaned_data['email']
            telefono = form.cleaned_data['telefono']
            etiqueta = form.cleaned_data['etiqueta']
            referencia = form.cleaned_data.get('referencia', '')
            calle = form.cleaned_data['calle']
            numero = form.cleaned_data['numero']
            ciudad = form.cleaned_data['ciudad']
            provincia = form.cleaned_data['provincia']
            codigo_postal = form.cleaned_data['codigo_postal']
            password = dni  # La contraseña será el mismo DNI

            user = User.objects.create_user(username=dni, email=email, password=password, first_name=nombre, last_name=apellido)
            cliente = Cliente.objects.create(user=user, dni=dni, telefono=telefono)
            Direccion.objects.create(cliente=cliente, etiqueta=etiqueta, referencia=referencia, calle=calle, numero=numero, ciudad=ciudad, provincia=provincia, codigo_postal=codigo_postal)

            # Enviar email con usuario y contraseña
            from django.core.mail import send_mail
            from django.conf import settings

            html_email = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#1f1712;padding:28px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:30px;letter-spacing:.04em;color:#d2ad3f;">IndiraGold</div>
                <div style="font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#eee3cf;margin-top:6px;">Bienvenida</div>
              </td>
            </tr>
            <tr>
              <td style="padding:34px;">
                <p style="margin:0 0 18px;font-size:16px;line-height:1.6;">
                  Hola <strong>{nombre}</strong>,
                </p>
                <p style="margin:0 0 24px;font-size:16px;line-height:1.6;">
                  ¡Tu cuenta en <strong>IndiraGold</strong> fue creada con éxito! Ya podés ingresar a nuestra tienda online.
                </p>

                <div style="background:#faf7f2;border-radius:12px;padding:20px;margin:24px 0;">
                  <div style="font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:#8c7e70;font-weight:700;margin-bottom:12px;">Tus datos de acceso</div>
                  <table style="width:100%;font-size:15px;">
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Usuario:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;color:#1f1712;">{dni}</td>
                    </tr>
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Contraseña:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;color:#1f1712;">{password}</td>
                    </tr>
                  </table>
                </div>

                <div style="background:#fff8e6;border:1px solid #f5d67a;border-radius:10px;padding:16px;margin:20px 0;">
                  <p style="margin:0;color:#8a6d00;font-size:14px;">
                    <strong>Importante:</strong> Por seguridad, te recomendamos cambiar tu contraseña después de iniciar sesión por primera vez.
                  </p>
                </div>

                <p style="margin:24px 0 0;font-size:15px;line-height:1.6;color:#786b60;">
                  ¡Gracias por ser parte de IndiraGold!
                </p>
              </td>
            </tr>
            <tr>
              <td style="background:#faf7f2;padding:22px;text-align:center;border-top:1px solid #eadfce;">
                <p style="margin:0;font-size:12px;color:#a39585;">
                  IndiraGold · indiragold.com.ar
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

            send_mail(
                'Bienvenida a IndiraGold',
                f'Hola {nombre}, tu cuenta fue creada. Usuario: {dni}, Contraseña: {password}',
                settings.EMAIL_HOST_USER,
                [email],
                fail_silently=True,
                html_message=html_email,
            )

            mensaje = 'Cliente registrado correctamente.'
            form = RegistroManualClienteForm()  # Limpiar formulario
        else:
            mensaje = 'Por favor revisa los datos ingresados.'
    else:
        form = RegistroManualClienteForm()
    return render(request, 'users/registro_manual_cliente.html', {'form': form, 'mensaje': mensaje})

@admin_required
def buscar_clientes(request):

    q = request.GET.get('q', '')

    clientes = User.objects.filter(is_staff=False).filter(
        Q(first_name__icontains=q)
        | Q(last_name__icontains=q)
        | Q(email__icontains=q)
        | Q(username__icontains=q)
    )[:5]

    data = []

    for cliente in clientes:

        data.append({

            'id': cliente.id,

            'nombre': f'{cliente.first_name} {cliente.last_name}',

            'email': cliente.email

        })

    return JsonResponse(data, safe=False)


@admin_required
def direcciones_cliente_ajax(request, cliente_id):
    cliente = get_object_or_404(Cliente, user_id=cliente_id)
    direcciones = direcciones_sin_duplicados(
        cliente.direcciones.all().order_by('etiqueta', 'calle', 'numero')
    )

    return JsonResponse({
        'success': True,
        'direcciones': [
            {
                'id': direccion.id,
                'etiqueta': direccion.etiqueta,
                'calle': direccion.calle,
                'numero': direccion.numero,
                'ciudad': direccion.ciudad,
                'provincia': direccion.provincia,
                'codigo_postal': direccion.codigo_postal,
                'referencia': direccion.referencia,
                'texto': (
                    f'{direccion.etiqueta}: {direccion.calle} {direccion.numero}, '
                    f'{direccion.ciudad}, {direccion.provincia} - CP {direccion.codigo_postal}'
                ),
            }
            for direccion in direcciones
        ],
    })


@admin_required
@require_POST
def crear_cliente_ajax(request):
    nombre = capitalizar_texto(request.POST.get('nombre', ''))
    apellido = capitalizar_texto(request.POST.get('apellido', ''))
    dni = request.POST.get('dni', '').strip()
    email = normalizar_email(request.POST.get('email', ''))
    telefono = request.POST.get('telefono', '').strip()

    if not all([nombre, apellido, dni, email, telefono]):
        return JsonResponse({'success': False, 'error': 'Completá todos los campos del cliente.'}, status=400)
    try:
        validate_email(email)
    except ValidationError:
        return JsonResponse({'success': False, 'error': 'Ingresá un email válido.'}, status=400)
    try:
        nombre = validar_nombre_persona(nombre, 'nombre')
        apellido = validar_nombre_persona(apellido, 'apellido')
        telefono = validar_telefono(telefono)
    except ValidationError as error:
        return JsonResponse({'success': False, 'error': error.messages[0]}, status=400)
    if not dni.isdigit() or len(dni) not in [7, 8]:
        return JsonResponse({'success': False, 'error': 'El DNI debe tener 7 u 8 números.'}, status=400)
    if User.objects.filter(username=dni).exists() or Cliente.objects.filter(dni=dni).exists():
        return JsonResponse({'success': False, 'error': 'Ya existe un cliente con ese DNI.'}, status=400)
    if email_en_uso(email):
        return JsonResponse({'success': False, 'error': 'Ya existe un usuario con ese email.'}, status=400)

    user = User.objects.create_user(
        username=dni,
        email=email,
        password=dni,
        first_name=nombre,
        last_name=apellido,
    )
    Cliente.objects.create(user=user, dni=dni, telefono=telefono)

    # Enviar email de bienvenida con credenciales
    from django.core.mail import send_mail
    from django.conf import settings

    html_email = f"""
<!doctype html>
<html>
  <body style="margin:0;padding:0;background:#f6f1eb;font-family:Arial,Helvetica,sans-serif;color:#1f1712;">
    <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f6f1eb;padding:32px 12px;">
      <tr>
        <td align="center">
          <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:580px;background:#fff;border-radius:18px;overflow:hidden;border:1px solid #eadfce;">
            <tr>
              <td style="background:#1f1712;padding:28px 32px;text-align:center;">
                <div style="font-family:Georgia,serif;font-size:30px;letter-spacing:.04em;color:#d2ad3f;">IndiraGold</div>
                <div style="font-size:11px;letter-spacing:.22em;text-transform:uppercase;color:#eee3cf;margin-top:6px;">Bienvenida</div>
              </td>
            </tr>
            <tr>
              <td style="padding:34px;">
                <p style="margin:0 0 18px;font-size:16px;line-height:1.6;">
                  Hola <strong>{nombre}</strong>,
                </p>
                <p style="margin:0 0 24px;font-size:16px;line-height:1.6;">
                  ¡Tu cuenta en <strong>IndiraGold</strong> fue creada con éxito! Ya podés ingresar a nuestra tienda online.
                </p>

                <div style="background:#faf7f2;border-radius:12px;padding:20px;margin:24px 0;">
                  <div style="font-size:12px;text-transform:uppercase;letter-spacing:.1em;color:#8c7e70;font-weight:700;margin-bottom:12px;">Tus datos de acceso</div>
                  <table style="width:100%;font-size:15px;">
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Usuario:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;color:#1f1712;">{dni}</td>
                    </tr>
                    <tr>
                      <td style="padding:8px 0;color:#786b60;">Contraseña:</td>
                      <td style="padding:8px 0;text-align:right;font-weight:700;color:#1f1712;">{dni}</td>
                    </tr>
                  </table>
                </div>

                <div style="background:#fff8e6;border:1px solid #f5d67a;border-radius:10px;padding:16px;margin:20px 0;">
                  <p style="margin:0;color:#8a6d00;font-size:14px;">
                    <strong>🔐 Importante:</strong> Por seguridad, te recomendamos cambiar tu contraseña después de iniciar sesión por primera vez.
                  </p>
                </div>

                <p style="margin:24px 0 0;font-size:15px;line-height:1.6;color:#786b60;">
                  ¡Gracias por ser parte de IndiraGold!
                </p>
              </td>
            </tr>
            <tr>
              <td style="padding:0 34px 34px;text-align:center;">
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

    try:
        send_mail(
            'Bienvenida a IndiraGold',
            f'Hola {nombre}, tu cuenta fue creada. Usuario: {dni} / Contraseña: {dni}',
            settings.EMAIL_HOST_USER,
            [email],
            fail_silently=True,
            html_message=html_email,
        )
    except Exception:
        pass

    return JsonResponse({
        'success': True,
        'cliente': {
            'id': user.id,
            'nombre': f'{nombre} {apellido}',
            'email': email,
        }
    })


def guardar_direccion_ajax(request, cliente):
    """Alta de dirección por AJAX (POS y checkout) con las mismas reglas que el perfil y el registro:
    CP de 4 números, provincia del listado, largos máximos y sin repetir. Devuelve (direccion, error)."""
    datos = request.POST.copy()
    datos['provincia'] = normalizar_provincia(datos.get('provincia', ''))
    form = NuevaDireccionForm(datos, initial={'cliente': cliente})
    if not form.is_valid():
        if 'provincia' in form.errors:
            return None, 'Elegí una provincia de la lista.'
        for campo, lista in form.errors.items():
            etiqueta = form.fields[campo].label if campo in form.fields else ''
            return None, f'{etiqueta}: {lista[0]}' if etiqueta and not lista[0].startswith(('El ', 'Ya ', 'Esta ')) else lista[0]
        return None, 'Revisá los datos de la dirección.'
    direccion = form.save(commit=False)
    direccion.cliente = cliente
    direccion.save()
    return direccion, None


@admin_required
@require_POST
def crear_direccion_ajax(request):
    cliente_id = request.POST.get('cliente_id')
    cliente = get_object_or_404(Cliente, user_id=cliente_id)

    direccion, error = guardar_direccion_ajax(request, cliente)
    if error:
        return JsonResponse({'success': False, 'error': error}, status=400)

    return JsonResponse({
        'success': True,
        'direccion': {
            'id': direccion.id,
            'texto': f'{direccion.etiqueta}: {direccion.calle} {direccion.numero}, {direccion.ciudad}, {direccion.provincia} - CP {direccion.codigo_postal}',
        },
    })


@login_required
@require_POST
def crear_direccion_cliente_ajax(request):
    cliente, _ = Cliente.objects.get_or_create(user=request.user)

    direccion, error = guardar_direccion_ajax(request, cliente)
    if error:
        return JsonResponse({'success': False, 'error': error}, status=400)

    return JsonResponse({
        'success': True,
        'direccion': {
            'id': direccion.id,
            'etiqueta': direccion.etiqueta,
            'calle': direccion.calle,
            'numero': direccion.numero,
            'ciudad': direccion.ciudad,
            'provincia': direccion.provincia,
            'codigo_postal': direccion.codigo_postal,
            'referencia': direccion.referencia,
        },
    })

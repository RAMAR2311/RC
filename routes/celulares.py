from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, send_file
from flask_login import login_required, current_user
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from models import db, Product, Sale, SaleDetail, SalePayment, ProductVariant, ArqueoCaja, Maneo, StockAdjustment, CambioCelular, SoporteTecnico
from decorators import admin_required
from datetime import datetime
import pytz
import os
from werkzeug.utils import secure_filename
from decimal import Decimal

celulares_bp = Blueprint('celulares_bp', __name__)

def obtener_hora_bogota():
    return datetime.now(pytz.timezone('America/Bogota')).replace(tzinfo=None)

@celulares_bp.route('/inventario')
@login_required
def inventario():
    q = request.args.get('q', '').strip()
    # Permitir filtrar por múltiples referencias
    referencias_seleccionadas = request.args.getlist('referencias')
    # Soporte por si viene una sola referencia como 'referencia' o separada por comas
    if not referencias_seleccionadas and request.args.get('referencia'):
        referencias_seleccionadas = [r.strip() for r in request.args.get('referencia').split(',') if r.strip()]
    estado = request.args.get('estado', 'activos').strip()
    page = request.args.get('page', 1, type=int)
    per_page = 20

    # Query for all celulares to calculate KPIs
    todos_celulares = Product.query.filter_by(tipo_inventario='celulares').all()
    
    stock_activo = 0
    costo_total = 0.0
    ventas_estimadas = 0.0
    
    for c in todos_celulares:
        if c.cantidad_stock > 0:
            stock_activo += c.cantidad_stock
            costo_total += float(c.precio_costo) * c.cantidad_stock
            ventas_estimadas += float(c.precio_sugerido) * c.cantidad_stock

    # Obtener lista única y ordenada de referencias de acuerdo con el estado filtrado
    # (Por defecto en 'activos', solo mostrar referencias que tengan stock > 0 para evitar nombres antiguos o en 0)
    ref_filter = [
        Product.tipo_inventario == 'celulares',
        Product.modelo_celular != None,
        Product.modelo_celular != ''
    ]

    if estado == 'activos':
        ref_filter.append(Product.cantidad_stock > 0)
    elif estado == 'maneo':
        ref_filter.append(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado == 'soporte':
        ref_filter.append(Product.soportes.any(SoporteTecnico.estado.in_(['EN_SOPORTE', 'EN_REPARACION', 'LISTO', 'NO_REPARABLE'])))
    elif estado == 'vendidos':
        ref_filter.append(Product.cantidad_stock == 0)
        ref_filter.append(~Product.maneos.any(Maneo.estado == 'PENDIENTE'))
        ref_filter.append(~Product.soportes.any(SoporteTecnico.estado.in_(['EN_SOPORTE', 'EN_REPARACION', 'LISTO', 'NO_REPARABLE'])))

    referencias_query = db.session.query(Product.modelo_celular).filter(*ref_filter).distinct().order_by(Product.modelo_celular.asc()).all()
    referencias_disponibles = [r[0] for r in referencias_query if r[0]]

    # Si el usuario ya tenía seleccionadas referencias en la URL, asegurarnos de que sigan visibles para desmarcarlas si lo desea
    for r_sel in referencias_seleccionadas:
        if r_sel and r_sel not in referencias_disponibles:
            referencias_disponibles.append(r_sel)
    referencias_disponibles.sort()

    # Celulares actualmente prestados a locales vecinos (Maneo pendiente)
    celulares_en_maneo = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.maneos.any(Maneo.estado == 'PENDIENTE')
    ).count()

    # Celulares actualmente en Soporte Técnico
    celulares_en_soporte = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.soportes.any(SoporteTecnico.estado.in_(['EN_SOPORTE', 'EN_REPARACION', 'LISTO', 'NO_REPARABLE']))
    ).count()

    from sqlalchemy.orm import selectinload, joinedload

    # Base query for table with eager loading of ventas, maneos y soportes
    base_query = Product.query.options(
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta),
        selectinload(Product.maneos),
        selectinload(Product.soportes)
    ).filter_by(tipo_inventario='celulares')

    if estado == 'activos':
        base_query = base_query.filter(Product.cantidad_stock > 0)
    elif estado == 'maneo':
        base_query = base_query.filter(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado == 'soporte':
        base_query = base_query.filter(Product.soportes.any(SoporteTecnico.estado.in_(['EN_SOPORTE', 'EN_REPARACION', 'LISTO', 'NO_REPARABLE'])))
    elif estado == 'vendidos':
        # Vendidos reales: sin stock y que no estén en préstamo de maneo ni soporte técnico
        base_query = base_query.filter(
            Product.cantidad_stock == 0,
            ~Product.maneos.any(Maneo.estado == 'PENDIENTE'),
            ~Product.soportes.any(SoporteTecnico.estado.in_(['EN_SOPORTE', 'EN_REPARACION', 'LISTO', 'NO_REPARABLE']))
        )

    if referencias_seleccionadas:
        base_query = base_query.filter(Product.modelo_celular.in_(referencias_seleccionadas))

    if q:
        base_query = base_query.filter(
            or_(
                Product.marca.ilike(f'%{q}%'),
                Product.modelo_celular.ilike(f'%{q}%'),
                Product.imei.ilike(f'%{q}%'),
                Product.imei2.ilike(f'%{q}%'),
                Product.proveedor.ilike(f'%{q}%'),
            )
        )

    paginacion = base_query.order_by(Product.fecha_creacion.desc()).paginate(
        page=page, per_page=per_page, error_out=False
    )

    # Resumen por referencia (SOLO celulares activos en stock) + desglose por capacidad
    resumen_refs_map = {}
    for c in todos_celulares:
        if c.cantidad_stock <= 0:
            continue
        ref = (c.modelo_celular or '').strip()
        if not ref:
            continue
        if ref not in resumen_refs_map:
            resumen_refs_map[ref] = {
                'referencia': ref,
                'cantidad_activos': 0,
                'precios_activos': [],
                'capacidades': {}
            }
        entry = resumen_refs_map[ref]
        entry['cantidad_activos'] += 1
        p_sug = float(c.precio_sugerido or 0)
        entry['precios_activos'].append(p_sug)

        cap = (c.memoria or 'Sin especificar').strip() or 'Sin especificar'
        if cap not in entry['capacidades']:
            entry['capacidades'][cap] = {'cantidad': 0, 'precios': []}
        entry['capacidades'][cap]['cantidad'] += 1
        entry['capacidades'][cap]['precios'].append(p_sug)

    referencias_resumen = []
    for ref in sorted(resumen_refs_map.keys()):
        entry = resumen_refs_map[ref]
        p_act = entry['precios_activos']
        caps_list = []
        for cap_name in sorted(entry['capacidades'].keys()):
            c_info = entry['capacidades'][cap_name]
            caps_list.append({
                'capacidad': cap_name,
                'cantidad': c_info['cantidad'],
                'precio_min': int(min(c_info['precios'])) if c_info['precios'] else 0,
                'precio_max': int(max(c_info['precios'])) if c_info['precios'] else 0,
            })
        referencias_resumen.append({
            'referencia': ref,
            'cantidad_activos': entry['cantidad_activos'],
            'precio_min_activo': int(min(p_act)) if p_act else 0,
            'precio_max_activo': int(max(p_act)) if p_act else 0,
            'capacidades': caps_list
        })

    return render_template('celulares/inventario.html', 
                           celulares=paginacion.items,
                           paginacion=paginacion,
                           q=q,
                           referencias_seleccionadas=referencias_seleccionadas,
                           referencia=referencias_seleccionadas[0] if len(referencias_seleccionadas) == 1 else '',
                           referencias_disponibles=referencias_disponibles,
                           referencias_resumen=referencias_resumen,
                           estado=estado,
                           stock_activo=stock_activo,
                           costo_total=costo_total,
                           ventas_estimadas=ventas_estimadas,
                           celulares_en_maneo=celulares_en_maneo,
                           celulares_en_soporte=celulares_en_soporte)

@celulares_bp.route('/prestar/<int:id>', methods=['POST'])
@login_required
def prestar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares' and not celular.imei:
        flash('El producto seleccionado no es un celular válido.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    if celular.cantidad_stock <= 0:
        flash(f'El celular "{celular.nombre}" no tiene unidades disponibles en stock para prestar.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    local_vecino = request.form.get('local_vecino', '').strip()
    if not local_vecino:
        flash('Debes indicar el nombre del local vecino o persona que recibe el celular.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))

    try:
        stock_anterior = celular.cantidad_stock
        celular.cantidad_stock -= 1

        nuevo_maneo = Maneo(
            product_id=celular.id,
            local_vecino=local_vecino,
            cantidad=1,
            precio_maneo=celular.precio_sugerido,
            estado='PENDIENTE'
        )
        db.session.add(nuevo_maneo)

        ajuste = StockAdjustment(
            product_id=celular.id,
            admin_id=current_user.id,
            tipo_movimiento=f'Préstamo (Maneo) a {local_vecino} [IMEI: {celular.imei or celular.sku}]',
            stock_anterior=stock_anterior,
            stock_nuevo=celular.cantidad_stock
        )
        db.session.add(ajuste)

        db.session.commit()
        flash(f'Celular {celular.nombre} (IMEI: {celular.imei}) entregado como préstamo a "{local_vecino}".', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el préstamo del celular: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.inventario', estado='maneo'))


from sqlalchemy.exc import IntegrityError

@celulares_bp.route('/nuevo', methods=['GET', 'POST'])
@login_required
@admin_required
def nuevo_celular():
    if request.method == 'POST':
        marca = request.form.get('marca', '').strip()
        modelo_celular = request.form.get('modelo_celular', '').strip()
        color = request.form.get('color', '').strip()
        bateria = request.form.get('bateria', '').strip()
        memoria = request.form.get('memoria', '').strip()
        imei = request.form.get('imei', '').strip() or None
        imei2 = request.form.get('imei2', '').strip() or None
        proveedor = request.form.get('proveedor', '').strip()
        inventario = request.form.get('inventario', '').strip()

        if imei:
            existente = Product.query.filter_by(imei=imei).first()
            if existente:
                flash(f'El IMEI "{imei}" ya se encuentra registrado en el sistema (Producto: {existente.nombre}). No se pueden duplicar IMEIs.', 'danger')
                return render_template('celulares/form_celular.html', celular=None)
        
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            nombre_completo = f"{tipo_dispositivo} {marca} {modelo_celular} {color} {memoria}".strip()
        else:
            nombre_completo = f"{marca} {modelo_celular} {color} {memoria}".strip()
            
        sku_base = f"CEL-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        imagen_filename = None
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                imagen_filename = filename
        
        nuevo = Product(
            nombre=nombre_completo,
            sku=sku_base,
            tipo_inventario='celulares',
            cantidad_stock=1, # Siempre 1 porque es un registro único
            precio_costo=float(precio_costo_str) if precio_costo_str else 0.0,
            precio_minimo=float(precio_minimo_str) if precio_minimo_str else 0.0,
            precio_sugerido=float(precio_sugerido_str) if precio_sugerido_str else 0.0,
            marca=marca,
            modelo_celular=modelo_celular,
            color=color,
            bateria=bateria,
            memoria=memoria,
            imei=imei,
            imei2=imei2,
            proveedor=proveedor,
            inventario=inventario,
            imagen=imagen_filename
        )
        
        try:
            db.session.add(nuevo)
            db.session.commit()
            flash(f'{tipo_dispositivo} ingresado al inventario exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
            
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei}" ya existe registrado en la base de datos.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar el dispositivo: {str(e)}', 'danger')

    return render_template('celulares/form_celular.html', celular=None)

@celulares_bp.route('/editar/<int:id>', methods=['GET', 'POST'])
@login_required
@admin_required
def editar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('El producto seleccionado no pertenece a este inventario.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if request.method == 'POST':
        imei_val = request.form.get('imei', '').strip() or None
        imei2_val = request.form.get('imei2', '').strip() or None

        if imei_val:
            existente = Product.query.filter(Product.imei == imei_val, Product.id != id).first()
            if existente:
                flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado ({existente.nombre}).', 'danger')
                return render_template('celulares/form_celular.html', celular=celular)

        celular.marca = request.form.get('marca', '').strip()
        celular.modelo_celular = request.form.get('modelo_celular', '').strip()
        celular.color = request.form.get('color', '').strip()
        celular.bateria = request.form.get('bateria', '').strip()
        celular.memoria = request.form.get('memoria', '').strip()
        celular.imei = imei_val
        celular.imei2 = imei2_val
        celular.proveedor = request.form.get('proveedor', '').strip()
        celular.inventario = request.form.get('inventario', '').strip()
        
        tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()
        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            celular.nombre = f"{tipo_dispositivo} {celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
        else:
            celular.nombre = f"{celular.marca} {celular.modelo_celular} {celular.color} {celular.memoria}".strip()
            
        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '')
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '')
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '')
        
        celular.precio_costo = float(precio_costo_str) if precio_costo_str else 0.0
        celular.precio_minimo = float(precio_minimo_str) if precio_minimo_str else 0.0
        celular.precio_sugerido = float(precio_sugerido_str) if precio_sugerido_str else 0.0
        
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                celular.imagen = filename
            
        try:
            db.session.commit()
            flash('Celular actualizado exitosamente.', 'success')
            return redirect(url_for('celulares_bp.inventario'))
        except IntegrityError:
            db.session.rollback()
            flash(f'El IMEI "{imei_val}" ya pertenece a otro celular registrado.', 'danger')
        except Exception as e:
            db.session.rollback()
            flash(f'Error al actualizar: {str(e)}', 'danger')
            
    return render_template('celulares/form_celular.html', celular=celular)

@celulares_bp.route('/eliminar/<int:id>', methods=['POST'])
@login_required
@admin_required
def eliminar_celular(id):
    celular = Product.query.get_or_404(id)
    if celular.tipo_inventario != 'celulares':
        flash('No es un celular', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if celular.detalles_venta:
        flash('No se puede eliminar porque ya tiene ventas asociadas.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    
    try:
        db.session.delete(celular)
        db.session.commit()
        flash('Modelo de celular eliminado exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al eliminar el modelo: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))
        
@celulares_bp.route('/editar_masivo', methods=['POST'])
@login_required
@admin_required
def editar_masivo_celulares():
    ids_raw = request.form.getlist('celular_ids')
    # También soportar IDs separados por coma si vienen de un solo campo
    if not ids_raw and request.form.get('celular_ids_str'):
        ids_raw = [x.strip() for x in request.form.get('celular_ids_str').split(',') if x.strip()]
        
    nueva_marca = request.form.get('nueva_marca', '').strip()
    nueva_referencia = request.form.get('nueva_referencia', '').strip()

    if not ids_raw:
        flash('No se seleccionó ningún equipo para la edición masiva.', 'warning')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    if not nueva_marca and not nueva_referencia:
        flash('Debes indicar al menos una nueva Marca o Referencia.', 'warning')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    try:
        ids = [int(i) for i in ids_raw]
    except ValueError:
        flash('Identificadores de equipos inválidos.', 'danger')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    equipos = Product.query.filter(Product.id.in_(ids), Product.tipo_inventario == 'celulares').all()

    if not equipos:
        flash('No se encontraron los equipos seleccionados en la base de datos.', 'danger')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    actualizados = 0
    for eq in equipos:
        if nueva_marca:
            eq.marca = nueva_marca
        if nueva_referencia:
            eq.modelo_celular = nueva_referencia

        # Reconstruir el nombre descriptivo respetando tipo, color y memoria
        nombre_base = eq.nombre or ''
        tipo = 'Celular'
        for prefijo in ['Computador', 'Laptop', 'Tablet', 'iPad', 'Gafas Inteligentes', 'Smartwatch', 'Reloj', 'Consola', 'Otro', 'Celular']:
            if nombre_base.startswith(prefijo):
                tipo = prefijo
                break

        partes = []
        if tipo and tipo != 'Otro':
            partes.append(tipo)
        if eq.marca:
            partes.append(eq.marca)
        if eq.modelo_celular:
            partes.append(eq.modelo_celular)
        if eq.color:
            partes.append(eq.color)
        if eq.memoria:
            partes.append(eq.memoria)

        eq.nombre = ' '.join(partes).strip()
        actualizados += 1

    try:
        db.session.commit()
        flash(f'¡Se actualizaron exitosamente {actualizados} equipos de forma masiva!', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al realizar la actualización masiva: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('celulares_bp.inventario'))


@celulares_bp.route('/precio-masivo-referencia', methods=['POST'])
@login_required
@admin_required
def precio_masivo_referencia():
    referencia = request.form.get('referencia', '').strip()
    capacidad = request.form.get('capacidad', '').strip()
    precio_raw = request.form.get('nuevo_precio_sugerido', '').replace(',', '').replace('.', '').strip()
    solo_activos = request.form.get('solo_activos') == 'on'

    if not referencia:
        flash('Debes seleccionar una referencia de celular.', 'warning')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    try:
        nuevo_precio = Decimal(precio_raw)
        if nuevo_precio <= 0:
            raise ValueError('Precio debe ser mayor a cero')
    except Exception:
        flash('Debes ingresar un precio sugerido válido mayor a 0.', 'danger')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    query = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.modelo_celular == referencia
    )
    if capacidad and capacidad != 'TODAS':
        if capacidad == 'Sin especificar':
            query = query.filter(or_(Product.memoria == None, Product.memoria == ''))
        else:
            query = query.filter(Product.memoria == capacidad)
    if solo_activos:
        query = query.filter(Product.cantidad_stock > 0)

    equipos = query.all()
    if not equipos:
        flash(f'No se encontraron celulares{" activos" if solo_activos else ""} con la referencia "{referencia}".', 'warning')
        return redirect(request.referrer or url_for('celulares_bp.inventario'))

    try:
        for eq in equipos:
            eq.precio_sugerido = nuevo_precio
        db.session.commit()
        precio_fmt = f"${int(nuevo_precio):,}".replace(',', '.')
        flash(f'Precio sugerido actualizado a {precio_fmt} para {len(equipos)} celular(es) de referencia "{referencia}".', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar precios masivamente: {str(e)}', 'danger')

    return redirect(request.referrer or url_for('celulares_bp.inventario'))

@celulares_bp.route('/clientes')
@login_required
@admin_required
def clientes():
    from models import SaleClient
    # Subconsulta para obtener el ID de registro más reciente para cada documento único
    subquery = db.session.query(
        db.func.max(SaleClient.id)
    ).group_by(SaleClient.documento).subquery()
    
    # Obtener los clientes correspondientes a esos IDs ordenados por nombre
    clientes_lista = SaleClient.query.filter(
        SaleClient.id.in_(subquery)
    ).order_by(SaleClient.nombre).all()
    
    return render_template('celulares/clientes.html', clientes=clientes_lista)

@celulares_bp.route('/clientes/detalle/<documento>')
@login_required
@admin_required
def detalle_cliente(documento):
    from models import SaleClient
    # Obtener todas las compras asociadas a este documento
    registros = SaleClient.query.filter_by(documento=documento).order_by(SaleClient.id.desc()).all()
    if not registros:
        flash('Cliente no encontrado.', 'warning')
        return redirect(url_for('celulares_bp.clientes'))
    cliente_info = registros[0]
    return render_template('celulares/detalle_cliente.html',
                           cliente=cliente_info,
                           registros=registros)

@celulares_bp.route('/api/cliente/buscar')
@login_required
def api_buscar_cliente():
    from models import SaleClient
    documento = request.args.get('documento', '').strip()
    if not documento:
        return jsonify({'encontrado': False})
    cliente = SaleClient.query.filter_by(documento=documento).order_by(SaleClient.id.desc()).first()
    if cliente:
        return jsonify({
            'encontrado': True, 
            'nombre': cliente.nombre, 
            'telefono': cliente.telefono,
            'email': cliente.email or '',
            'direccion': cliente.direccion or ''
        })
    return jsonify({'encontrado': False})

@celulares_bp.route('/venta', methods=['GET', 'POST'])
@login_required
def venta():
    # Mostrar solo celulares que están en stock
    celulares_disponibles = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0
    ).all()
    
    if request.method == 'POST':
        celular_id = request.form.get('celular_id')
        precio_venta_final = float(request.form.get('precio_venta_final', 0.0))
        
        # Pagos mixtos
        metodos_pago = request.form.getlist('metodo_pago[]')
        montos_pago = request.form.getlist('monto_pago[]')
        
        if not celular_id or not metodos_pago or not montos_pago:
            flash('Datos incompletos para la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        celular = Product.query.get(celular_id)
        if not celular or celular.cantidad_stock < 1:
            flash('El celular seleccionado no está disponible en stock.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        if precio_venta_final < float(celular.precio_minimo) and current_user.rol != 'admin':
            flash(f'El precio de venta no puede ser menor al mínimo permitido (${celular.precio_minimo:,.2f}).', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Crear la Venta General (Se registrará en cajas)
        nueva_venta = Sale(
            vendedor_id=current_user.id,
            monto_total=precio_venta_final,
            # metode_pago is legacy, we can put the primary one or 'mixto'
            metodo_pago=metodos_pago[0] if len(metodos_pago) == 1 else 'mixto',
            tipo_venta='celulares'
        )
        db.session.add(nueva_venta)
        db.session.flush()
        
        # Registrar pagos
        suma_pagos = 0.0
        for mp, monto in zip(metodos_pago, montos_pago):
            monto_float = float(monto)
            if monto_float > 0:
                pago = SalePayment(
                    sale_id=nueva_venta.id,
                    metodo_pago=mp,
                    monto=monto_float
                )
                db.session.add(pago)
                suma_pagos += monto_float
                
        if abs(suma_pagos - precio_venta_final) > 0.01:
            db.session.rollback()
            flash('La suma de los métodos de pago no coincide con el total de la venta.', 'danger')
            return redirect(url_for('celulares_bp.venta'))
            
        # Registrar detalle
        detalle = SaleDetail(
            sale_id=nueva_venta.id,
            product_id=celular.id,
            cantidad_vendida=1,
            precio_venta_final=precio_venta_final
        )
        db.session.add(detalle)
        
        # Descontar stock
        celular.cantidad_stock -= 1

        # Registrar factura al proveedor si corresponde (omitido para carga masiva de celulares)
        if celular.genera_factura_proveedor_auto:
            from models import Provider, ProviderInvoice
            provider_obj = Provider.query.filter(Provider.nombre.ilike(celular.proveedor.strip())).first()
            if provider_obj and celular.precio_costo and float(celular.precio_costo) > 0:
                ref_factura = celular.modelo_celular if celular.modelo_celular else celular.nombre
                if celular.imei:
                    ref_factura = f"{ref_factura} (IMEI: {celular.imei})"
                factura_prov = ProviderInvoice(
                    provider_id=provider_obj.id,
                    sale_id=nueva_venta.id,
                    monto_total=float(celular.precio_costo),
                    numero_factura=ref_factura,
                    descripcion=f"Venta #{nueva_venta.id}"
                )
                db.session.add(factura_prov)
        
        try:
            db.session.commit()
            flash('Venta de celular registrada exitosamente.', 'success')
            return redirect(url_for('celulares_bp.historial_ventas'))
        except Exception as e:
            db.session.rollback()
            flash(f'Error al registrar la venta: {str(e)}', 'danger')
            
    return render_template('celulares/venta.html', celulares=celulares_disponibles)

@celulares_bp.route('/ventas/historial')
@login_required
def historial_ventas():
    filtro_inventario = request.args.get('inventario', '').strip()
    
    # Obtener opciones únicas de inventario para el filtro
    inventarios_disponibles = db.session.query(Product.inventario).filter(
        Product.tipo_inventario == 'celulares',
        Product.inventario != None,
        Product.inventario != ''
    ).distinct().all()
    inventarios_disponibles = [inv[0] for inv in inventarios_disponibles if inv[0]]

    # Obtener las ventas donde haya al menos un detalle de un producto tipo 'celulares'
    query = Sale.query.join(SaleDetail).join(Product).filter(
        Product.tipo_inventario == 'celulares'
    )
    
    if filtro_inventario:
        query = query.filter(Product.inventario == filtro_inventario)
        
    ventas_celulares = query.order_by(Sale.fecha_venta.desc()).all()
    
    # Para la vista, queremos mostrar datos específicos
    datos_historial = []
    for v in ventas_celulares:
        # En caso de ventas mixtas, filtramos solo los detalles de celulares (aunque usualmente será 1)
        detalles_cel = [d for d in v.detalles if d.producto and d.producto.tipo_inventario == 'celulares']
        for d in detalles_cel:
            datos_historial.append({
                'id_detalle': d.id,
                'id_venta': v.id,
                'fecha': v.fecha_venta,
                'vendedor': v.vendedor.nombre,
                'celular': f"{d.producto.nombre} (IMEI: {d.producto.imei or 'N/A'})",
                'inventario': d.producto.inventario or 'N/A',
                'precio_venta': d.precio_venta_final,
                'metodo_pago': v.metodo_pago_display,
                'ok_contabilidad': getattr(d, 'ok_contabilidad', False),
                'ok_inventario': getattr(d, 'ok_inventario', False)
            })
            
    return render_template('celulares/historial_ventas.html', 
                           historial=datos_historial, 
                           inventarios_disponibles=inventarios_disponibles,
                           filtro_inventario=filtro_inventario)

@celulares_bp.route('/toggle_ok_contabilidad/<int:detail_id>', methods=['POST'])
@login_required
@admin_required
def toggle_ok_contabilidad(detail_id):
    detalle = SaleDetail.query.get_or_404(detail_id)
    detalle.ok_contabilidad = not detalle.ok_contabilidad
    db.session.commit()
    return jsonify({'success': True, 'ok_contabilidad': detalle.ok_contabilidad})

@celulares_bp.route('/toggle_ok_inventario/<int:detail_id>', methods=['POST'])
@login_required
@admin_required
def toggle_ok_inventario(detail_id):
    detalle = SaleDetail.query.get_or_404(detail_id)
    detalle.ok_inventario = not detalle.ok_inventario
    db.session.commit()
    return jsonify({'success': True, 'ok_inventario': detalle.ok_inventario})



import pandas as pd
import io

@celulares_bp.route('/exportar_excel')
@login_required
@admin_required
def exportar_excel():
    estado = request.args.get('estado', 'todos').strip()
    fecha_inicio_str = request.args.get('fecha_inicio', '').strip()
    fecha_fin_str = request.args.get('fecha_fin', '').strip()

    from sqlalchemy.orm import selectinload, joinedload
    query = Product.query.options(
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta).joinedload(Sale.vendedor),
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta).joinedload(Sale.cliente),
        selectinload(Product.detalles_venta).joinedload(SaleDetail.venta).joinedload(Sale.asesor),
        selectinload(Product.maneos)
    ).filter_by(tipo_inventario='celulares')

    # Filtrar por estado si aplica
    if estado == 'activos':
        query = query.filter(Product.cantidad_stock > 0)
    elif estado == 'maneo':
        query = query.filter(Product.maneos.any(Maneo.estado == 'PENDIENTE'))
    elif estado == 'vendidos':
        query = query.filter(
            Product.cantidad_stock == 0,
            ~Product.maneos.any(Maneo.estado == 'PENDIENTE')
        )

    # Filtrar por rango de fechas (Fecha de Creación o Fecha de Venta si está vendido)
    if fecha_inicio_str:
        try:
            dt_inicio = datetime.strptime(fecha_inicio_str, '%Y-%m-%d')
            query = query.filter(Product.fecha_creacion >= dt_inicio)
        except ValueError:
            pass

    if fecha_fin_str:
        try:
            dt_fin = datetime.strptime(fecha_fin_str + ' 23:59:59', '%Y-%m-%d %H:%M:%S')
            query = query.filter(Product.fecha_creacion <= dt_fin)
        except ValueError:
            pass

    productos = query.order_by(Product.fecha_creacion.desc()).all()

    filas = []
    for p in productos:
        # Determinar estado
        maneo_pendiente = next((m for m in p.maneos if m.estado == 'PENDIENTE'), None)
        if maneo_pendiente:
            estado_desc = f"EN MANEO (Prestado a {maneo_pendiente.local_vecino})"
        elif p.cantidad_stock > 0:
            estado_desc = "ACTIVO / EN STOCK"
        else:
            estado_desc = "VENDIDO"

        # Datos de venta si existe
        ultima_venta = None
        if p.detalles_venta:
            for det in p.detalles_venta:
                if det and getattr(det, 'venta', None):
                    ultima_venta = det.venta
                    break

        fecha_venta_str = ultima_venta.fecha.strftime('%d/%m/%Y %H:%M') if (ultima_venta and getattr(ultima_venta, 'fecha', None)) else 'N/A'
        ticket_id = f"#{ultima_venta.id}" if (ultima_venta and getattr(ultima_venta, 'id', None)) else 'N/A'
        vendedor_nombre = ultima_venta.vendedor.nombre if (ultima_venta and getattr(ultima_venta, 'vendedor', None) and getattr(ultima_venta.vendedor, 'nombre', None)) else 'N/A'
        asesor_nombre = ultima_venta.asesor.nombre if (ultima_venta and getattr(ultima_venta, 'asesor', None) and getattr(ultima_venta.asesor, 'nombre', None)) else 'N/A'
        cliente_nombre = ultima_venta.cliente.nombre if (ultima_venta and getattr(ultima_venta, 'cliente', None) and getattr(ultima_venta.cliente, 'nombre', None)) else 'N/A'
        cliente_doc = ultima_venta.cliente.documento if (ultima_venta and getattr(ultima_venta, 'cliente', None) and getattr(ultima_venta.cliente, 'documento', None)) else 'N/A'
        cliente_tel = ultima_venta.cliente.telefono if (ultima_venta and getattr(ultima_venta, 'cliente', None) and getattr(ultima_venta.cliente, 'telefono', None)) else 'N/A'

        filas.append({
            'ID Dispositivo': p.id,
            'Estado': estado_desc,
            'Stock Actual': p.cantidad_stock,
            'Marca': p.marca or 'N/A',
            'Referencia (Modelo)': p.modelo_celular or 'N/A',
            'Capacidad': p.memoria or 'N/A',
            'Color': p.color or 'N/A',
            'Batería': p.bateria or 'N/A',
            'IMEI 1': p.imei or 'N/A',
            'IMEI 2': p.imei2 or 'N/A',
            'Tipo / Clasificación': p.inventario or 'N/A',
            'Proveedor': p.proveedor or 'N/A',
            'Precio Costo': float(p.precio_costo or 0),
            'Precio Mínimo': float(p.precio_minimo or 0),
            'Precio Sugerido': float(p.precio_sugerido or 0),
            'Fecha Ingreso': p.fecha_creacion.strftime('%d/%m/%Y %H:%M') if p.fecha_creacion else 'N/A',
            'Ticket Venta': ticket_id,
            'Fecha Venta': fecha_venta_str,
            'Vendedor (Caja)': vendedor_nombre,
            'Asesor': asesor_nombre,
            'Cliente': cliente_nombre,
            'Doc. Cliente': cliente_doc,
            'Tel. Cliente': cliente_tel
        })

    df = pd.DataFrame(filas)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Inventario Celulares')

    output.seek(0)
    nombre_archivo = f"inventario_celulares_{datetime.now().strftime('%Y%m%d_%H%M%S')}.xlsx"
    return send_file(
        output,
        download_name=nombre_archivo,
        as_attachment=True,
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )


@celulares_bp.route('/descargar_plantilla')
@login_required
@admin_required
def descargar_plantilla():
    # Definir las cabeceras exactas incluyendo TIPO DISPOSITIVO
    columnas = ['TIPO DISPOSITIVO', 'MARCA', 'REFERENCIA', 'CAPACIDAD', 'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO']
    df = pd.DataFrame(columns=columnas)
    
    # Crear un buffer en memoria
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Plantilla Celulares')
    
    output.seek(0)
    return send_file(output, download_name='plantilla_celulares.xlsx', as_attachment=True, mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

@celulares_bp.route('/importar_excel', methods=['POST'])
@login_required
@admin_required
def importar_excel():
    if 'archivo_excel' not in request.files:
        flash('No se subió ningún archivo.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    file = request.files['archivo_excel']
    if file.filename == '':
        flash('El archivo está vacío.', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    if not file.filename.endswith(('.xlsx', '.xls')):
        flash('Formato de archivo no válido. Debe ser Excel (.xlsx o .xls).', 'danger')
        return redirect(url_for('celulares_bp.inventario'))
        
    try:
        df = pd.read_excel(file)
        # Limpiar nombres de columnas (quitar espacios extra y pasarlas a mayúsculas)
        df.columns = df.columns.str.strip().str.upper()
        
        columnas_esperadas = ['MARCA', 'REFERENCIA', 'CAPACIDAD', 'BATERIA', 'COLOR', 'IMEI 1', 'IMEI 2', 'PROVEEDOR', 'INVENTARIO', 'COSTO', 'P. MINIMO', 'P. SUGERIDO']
        
        for col in columnas_esperadas:
            if col not in df.columns:
                flash(f'El archivo no tiene la columna requerida: {col}', 'danger')
                return redirect(url_for('celulares_bp.inventario'))
                
        # Limpiar NaNs
        df = df.fillna('')
        
        exitosos = 0
        omitidos = 0
        imeis_omitidos = []
        
        # Pre-cargar todos los IMEIs existentes en la base de datos para máxima velocidad y evitar autoflush
        imeis_existentes_db = set(
            row[0] for row in db.session.query(Product.imei).filter(Product.imei.isnot(None)).all()
        )
        imeis_procesados_lote = set()
        
        for index, row in df.iterrows():
            imei1 = str(row['IMEI 1']).strip()
            # Si el IMEI está vacío, omitimos la fila
            if not imei1 or imei1.lower() in ['nan', 'none']:
                continue
                
            # Limpiamos decimales en caso de que pandas haya leido el IMEI como float e.g. 123456.0
            if imei1.endswith('.0'):
                imei1 = imei1[:-2]
                
            # Verificar si existe en la base de datos o si viene duplicado en el mismo archivo
            if imei1 in imeis_existentes_db or imei1 in imeis_procesados_lote:
                omitidos += 1
                if len(imeis_omitidos) < 5:
                    imeis_omitidos.append(imei1)
                continue
                
            imeis_procesados_lote.add(imei1)
                
            tipo_disp_raw = str(row.get('TIPO DISPOSITIVO', '')).strip()
            if not tipo_disp_raw:
                tipo_disp = 'Celular'
            elif tipo_disp_raw.lower() in ['otro', 'ninguno', 'n/a']:
                tipo_disp = ''
            else:
                tipo_disp = tipo_disp_raw

            marca = str(row['MARCA']).strip()
            referencia = str(row['REFERENCIA']).strip()
            memoria = str(row['CAPACIDAD']).strip()
            bateria_raw = str(row['BATERIA']).strip()
            bateria = bateria_raw
            if bateria_raw:
                if not bateria_raw.endswith('%'):
                    try:
                        val = float(bateria_raw)
                        if val <= 1.0 and val > 0:
                            bateria = f"{int(val * 100)}%"
                        else:
                            bateria = f"{int(val)}%"
                    except ValueError:
                        pass
            color = str(row['COLOR']).strip()
            
            imei2 = str(row['IMEI 2']).strip()
            if imei2.endswith('.0'):
                imei2 = imei2[:-2]
            if not imei2 or imei2.lower() in ['nan', 'none']:
                imei2 = None
                
            proveedor = str(row['PROVEEDOR']).strip()
            inventario = str(row.get('INVENTARIO', '')).strip()
            
            # Limpiar precios (quitar $ y comas/puntos si vienen como texto)
            def clean_price(val):
                val = str(val).strip().replace('$', '').replace(',', '').replace(' ', '')
                try:
                    return float(val) if val else 0.0
                except:
                    return 0.0
                    
            costo = clean_price(row['COSTO'])
            minimo = clean_price(row['P. MINIMO'])
            sugerido = clean_price(row['P. SUGERIDO'])
            
            if tipo_disp:
                nombre_completo = f"{tipo_disp} {marca} {referencia} {color} {memoria}".strip()
            else:
                nombre_completo = f"{marca} {referencia} {color} {memoria}".strip()
            sku_base = f"CELM-{datetime.now().strftime('%Y%m%d%H%M%S%f')}-{index}"
            
            nuevo = Product(
                nombre=nombre_completo,
                sku=sku_base,
                tipo_inventario='celulares',
                cantidad_stock=1,
                precio_costo=costo,
                precio_minimo=minimo,
                precio_sugerido=sugerido,
                marca=marca,
                modelo_celular=referencia,
                color=color,
                bateria=bateria,
                memoria=memoria,
                imei=imei1,
                imei2=imei2,
                proveedor=proveedor,
                inventario=inventario
            )
            
            db.session.add(nuevo)
            exitosos += 1
            
        db.session.commit()
        
        mensaje = f'Carga Masiva completada: {exitosos} equipos subidos exitosamente.'
        if omitidos > 0:
            ejemplos = ', '.join(imeis_omitidos)
            if omitidos > len(imeis_omitidos):
                ejemplos += ', etc.'
            mensaje += f' Se omitieron {omitidos} equipos porque su IMEI ya existía en el sistema o estaba duplicado en el Excel ({ejemplos}).'
            
        flash(mensaje, 'success' if exitosos > 0 else 'warning')
        
    except Exception as e:
        db.session.rollback()
        flash(f'Ocurrió un error procesando el Excel: {str(e)}', 'danger')
        
    return redirect(url_for('celulares_bp.inventario'))


@celulares_bp.route('/trazabilidad', methods=['GET'])
@login_required
def trazabilidad():
    imei_query = request.args.get('imei', '').strip()
    clean_imei = imei_query.replace('-EXT', '').strip()
    
    eventos = []
    producto_info = None
    
    if clean_imei:
        # 1. Buscar productos que contengan el IMEI (históricos, -EXT, -OLD- o activos)
        productos = Product.query.filter(
            or_(
                Product.imei == clean_imei,
                Product.imei2 == clean_imei,
                Product.imei == f"{clean_imei}-EXT",
                Product.imei.like(f"%{clean_imei}%"),
                Product.imei2.like(f"%{clean_imei}%")
            )
        ).order_by(Product.fecha_creacion.asc()).all()
        
        # Guardar info principal del equipo si se encuentra
        if productos:
            p_latest = productos[-1] # El registro más reciente
            estado_vivo = 'Vendido / Salida'
            if p_latest.maneo_activo:
                estado_vivo = f'En Maneo ({p_latest.maneo_activo.local_vecino})'
            elif p_latest.soporte_activo:
                estado_vivo = f'En Soporte ({p_latest.soporte_activo.tecnico_nombre})'
            elif p_latest.cantidad_stock > 0:
                estado_vivo = 'En Stock (Disponible)'
            else:
                cambio_esp = CambioCelular.query.filter_by(product_id=p_latest.id, estado='EN_ESPERA').first()
                if cambio_esp:
                    estado_vivo = f'En Espera de Cambio ({cambio_esp.persona_nombre})'

            producto_info = {
                'id': p_latest.id,
                'nombre': p_latest.nombre,
                'marca': p_latest.marca,
                'modelo': p_latest.modelo_celular,
                'color': p_latest.color,
                'bateria': p_latest.bateria,
                'memoria': p_latest.memoria,
                'imei1': p_latest.imei,
                'imei2': p_latest.imei2,
                'proveedor': p_latest.proveedor,
                'inventario': p_latest.inventario,
                'stock_actual': p_latest.cantidad_stock,
                'estado_vivo': estado_vivo,
                'precio_costo': p_latest.precio_costo,
                'precio_sugerido': p_latest.precio_sugerido
            }

        # Evento 1: Ingreso a inventario (para cada producto encontrado)
        for p in productos:
            eventos.append({
                'tipo': 'COMPRA_INGRESO',
                'titulo': f'Ingreso a Inventario ({p.inventario or "Tienda"})',
                'fecha': p.fecha_creacion,
                'icono': 'fa-solid fa-boxes-stacked text-primary',
                'badge_color': 'bg-primary text-white',
                'detalles': {
                    'Producto': p.nombre,
                    'Proveedor': p.proveedor or 'Cliente/Externo',
                    'Inventario': p.inventario or 'N/A',
                    'Precio Costo': f"${float(p.precio_costo or 0):,.0f}".replace(',', '.'),
                    'Precio Sugerido': f"${float(p.precio_sugerido or 0):,.0f}".replace(',', '.'),
                    'Estado Stock': 'En Stock (Disponible)' if p.cantidad_stock > 0 else 'Agotado (Vendido)'
                }
            })

        # 2. Buscar Ventas (SaleDetail) vinculadas a los productos o al IMEI
        from models import ProviderInvoice
        p_ids = [p.id for p in productos]
        
        # Buscar también productos hermanos (ej. si existió con -EXT o duplicado)
        hermanos = Product.query.filter(
            or_(
                Product.imei == f"{clean_imei}-EXT",
                Product.imei == clean_imei,
                Product.imei2 == clean_imei
            )
        ).all()
        for h in hermanos:
            if h.id not in p_ids:
                p_ids.append(h.id)

        # Buscar ventas directas en SaleDetail
        detalles_venta = []
        if p_ids:
            detalles_venta = SaleDetail.query.filter(SaleDetail.product_id.in_(p_ids)).all()
        
        ventas_procesadas = set()
        for d in detalles_venta:
            v = d.venta
            if not v or v.id in ventas_procesadas:
                continue
            ventas_procesadas.add(v.id)
            
            cliente_nombre = 'Cliente General'
            if hasattr(v, 'cliente') and v.cliente:
                cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
                
            eventos.append({
                'tipo': 'VENTA',
                'titulo': f'Venta de Celular (Factura #{v.id})',
                'fecha': v.fecha_venta,
                'icono': 'fa-solid fa-cart-shopping text-success',
                'badge_color': 'bg-success text-white',
                'sale_id': v.id,
                'detalles': {
                    'Factura': f"#{v.id}",
                    'Cliente': cliente_nombre,
                    'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                    'Sucursal': v.sucursal or 'N/A',
                    'Precio Venta Final': f"${float(d.precio_venta_final or 0):,.0f}".replace(',', '.'),
                    'Método de Pago': v.metodo_pago_display,
                    'OK Contabilidad': 'SÍ' if d.ok_contabilidad else 'NO',
                    'OK Inventario': 'SÍ' if d.ok_inventario else 'NO'
                }
            })

        # Si aún no encontró la venta en SaleDetail, buscar a través de ProviderInvoice generada para este IMEI
        if clean_imei:
            invoices_prov = ProviderInvoice.query.filter(
                or_(
                    ProviderInvoice.numero_factura.ilike(f"%{clean_imei}%"),
                    ProviderInvoice.descripcion.ilike(f"%{clean_imei}%")
                )
            ).all()
            for inv in invoices_prov:
                if inv.sale and inv.sale.id not in ventas_procesadas:
                    v = inv.sale
                    ventas_procesadas.add(v.id)
                    cliente_nombre = 'Cliente General'
                    if hasattr(v, 'cliente') and v.cliente:
                        cliente_nombre = f"{v.cliente.nombre} (Doc: {v.cliente.documento})"
                    
                    eventos.append({
                        'tipo': 'VENTA',
                        'titulo': f'Venta de Celular (Factura #{v.id})',
                        'fecha': v.fecha_venta,
                        'icono': 'fa-solid fa-cart-shopping text-success',
                        'badge_color': 'bg-success text-white',
                        'sale_id': v.id,
                        'detalles': {
                            'Factura': f"#{v.id}",
                            'Cliente': cliente_nombre,
                            'Vendedor': v.vendedor.nombre if v.vendedor else 'N/A',
                            'Sucursal': v.sucursal or 'N/A',
                            'Monto Venta': f"${float(v.monto_total or 0):,.0f}".replace(',', '.'),
                            'Método de Pago': v.metodo_pago_display,
                            'Proveedor Liquidado': inv.provider.nombre if inv.provider else 'N/A'
                        }
                    })

        # 3. Buscar Retomas (Retoma) vinculadas al IMEI
        from models import Retoma
        retomas = Retoma.query.filter(
            or_(
                Retoma.imei1 == clean_imei,
                Retoma.imei2 == clean_imei,
                Retoma.imei1.like(f"%{clean_imei}%"),
                Retoma.imei2.like(f"%{clean_imei}%")
            )
        ).all()

        for r in retomas:
            eventos.append({
                'tipo': 'RETOMA',
                'titulo': f'Recibido como Retoma (Retoma #{r.id})',
                'fecha': r.fecha_registro,
                'icono': 'fa-solid fa-recycle text-warning',
                'badge_color': 'bg-warning text-dark',
                'sale_id': r.sale_id,
                'detalles': {
                    'Equipo Entregado': f"{r.marca or ''} {r.modelo}".strip(),
                    'Valor de Retoma': f"${float(r.valor_retoma or 0):,.0f}".replace(',', '.'),
                    'Costo Arreglos': f"${float(r.arreglos or 0):,.0f}".replace(',', '.'),
                    'Vendedor Receptor': r.vendedor.nombre if r.vendedor else 'N/A',
                    'Estado': r.estado.upper(),
                    'OK Contabilidad': 'SÍ' if r.ok_contabilidad else 'NO',
                    'Observaciones': r.observaciones or 'Sin notas'
                }
            })

        # 4. Buscar Préstamos de Maneo vinculados (apertura y cierre)
        for p in productos:
            for m in p.maneos:
                eventos.append({
                    'tipo': 'MANEO',
                    'titulo': f'Préstamo a Local Vecino ({m.local_vecino})',
                    'fecha': m.fecha_prestamo,
                    'icono': 'fa-solid fa-handshake text-info',
                    'badge_color': 'bg-info text-dark',
                    'detalles': {
                        'Local Receptor': m.local_vecino,
                        'Precio Maneo': f"${float(m.precio_maneo or 0):,.0f}".replace(',', '.') if m.precio_maneo is not None else 'Sugerido',
                        'Estado': m.estado,
                        'Fecha Préstamo': m.fecha_prestamo.strftime('%d/%m/%Y %H:%M') if m.fecha_prestamo else 'N/A',
                        'Fecha Resolución': m.fecha_resolucion.strftime('%d/%m/%Y %H:%M') if m.fecha_resolucion else 'Pendiente'
                    }
                })
                if m.fecha_resolucion and m.estado in ('FACTURADO', 'DEVUELTO'):
                    eventos.append({
                        'tipo': 'MANEO_CIERRE',
                        'titulo': f'Resolución de Maneo: {m.estado} ({m.local_vecino})',
                        'fecha': m.fecha_resolucion,
                        'icono': 'fa-solid fa-check-double text-success' if m.estado == 'FACTURADO' else 'fa-solid fa-rotate-left text-secondary',
                        'badge_color': 'bg-success text-white' if m.estado == 'FACTURADO' else 'bg-secondary text-white',
                        'detalles': {
                            'Local': m.local_vecino,
                            'Resultado': m.estado,
                            'Cantidad': m.cantidad
                        }
                    })

        # 5. Buscar Soporte Técnico (ingreso y salida)
        soportes_q = SoporteTecnico.query.filter(
            or_(
                SoporteTecnico.product_id.in_(p_ids) if p_ids else False,
                SoporteTecnico.imei.ilike(f"%{clean_imei}%")
            )
        ).all()
        soportes_vistos = set()
        for s in soportes_q:
            if s.id in soportes_vistos:
                continue
            soportes_vistos.add(s.id)
            eventos.append({
                'tipo': 'SOPORTE_INGRESO',
                'titulo': f'Envío a Soporte Técnico (Orden #{s.id})',
                'fecha': s.fecha_ingreso,
                'icono': 'fa-solid fa-screwdriver-wrench text-primary',
                'badge_color': 'bg-primary text-white',
                'detalles': {
                    'Orden': f"#{s.id}",
                    'Origen': (s.origen or 'inventario').upper(),
                    'Técnico Encargado': s.tecnico_nombre,
                    'Asesor Responsable': s.asesor_nombre or 'N/A',
                    'Tipo de Arreglo': s.tipo_arreglo or 'General',
                    'Falla Reportada': s.falla_reportada,
                    'Estado Actual': s.estado
                }
            })
            if s.fecha_salida or s.estado == 'DEVUELTO':
                eventos.append({
                    'tipo': 'SOPORTE_SALIDA',
                    'titulo': f'Salida de Soporte Técnico (Orden #{s.id})',
                    'fecha': s.fecha_salida or s.fecha_ingreso,
                    'icono': 'fa-solid fa-circle-check text-success',
                    'badge_color': 'bg-success text-white',
                    'detalles': {
                        'Orden': f"#{s.id}",
                        'Técnico': s.tecnico_nombre,
                        'Diagnóstico': s.diagnostico or 'Sin notas',
                        'Solución / Trabajo': s.trabajo_realizado or 'Sin notas',
                        'Costo Reparación': f"${float(s.costo_reparacion or 0):,.0f}".replace(',', '.'),
                        'Finalizado Por': s.resuelto_por.nombre if s.resuelto_por else 'N/A'
                    }
                })

        # 6. Buscar Garantías (como equipo reportado o como equipo entregado en cambio)
        from models import Warranty
        garantias_q = Warranty.query.filter(
            or_(
                Warranty.product_id.in_(p_ids) if p_ids else False,
                Warranty.replacement_product_id.in_(p_ids) if p_ids else False,
                Warranty.nombre_manual.ilike(f"%{clean_imei}%")
            )
        ).all()
        for w in garantias_q:
            cliente_g = w.sale.cliente.nombre if w.sale and w.sale.cliente else 'N/A'
            if (w.product_id in p_ids) or (w.nombre_manual and clean_imei.lower() in w.nombre_manual.lower()):
                eventos.append({
                    'tipo': 'GARANTIA',
                    'titulo': f'Ingreso a Garantía (Orden #{w.id})',
                    'fecha': w.created_at,
                    'icono': 'fa-solid fa-shield-halved text-danger',
                    'badge_color': 'bg-danger text-white',
                    'sale_id': w.sale_id,
                    'warranty_id': w.id,
                    'detalles': {
                        'Garantía': f"#{w.id}",
                        'Factura Origen': f"#{w.sale_id}",
                        'Cliente': cliente_g,
                        'Motivo (Falla)': w.reason,
                        'Estado': w.estado_actual,
                        'Devuelto a Inventario': 'SÍ' if w.devuelto_inventario else 'NO',
                        'Equipo Cambio': f"{w.replacement_product.nombre} ({w.replacement_product.imei or 'S/N'})" if w.replacement_product else 'Ninguno',
                        'Notas Admin': w.admin_notes or 'Sin notas'
                    }
                })
            if w.replacement_product_id and w.replacement_product_id in p_ids:
                eventos.append({
                    'tipo': 'GARANTIA_CAMBIO',
                    'titulo': f'Entregado como Cambio de Garantía (#{w.id})',
                    'fecha': w.created_at,
                    'icono': 'fa-solid fa-right-left text-success',
                    'badge_color': 'bg-success text-white',
                    'sale_id': w.cambio_sale_id or w.sale_id,
                    'warranty_id': w.id,
                    'detalles': {
                        'Garantía': f"#{w.id}",
                        'Cliente': cliente_g,
                        'Equipo Original Garantía': w.product.nombre if w.product else (w.nombre_manual or 'N/A'),
                        'Excedente Cobrado': f"${float(w.excedente_cobrado or 0):,.0f}".replace(',', '.'),
                        'Factura Excedente': f"#{w.cambio_sale_id}" if w.cambio_sale_id else 'Sin excedente'
                    }
                })

        # 7. Buscar Cambios de Celulares (salidas, devoluciones e ingresos)
        cambios_q = CambioCelular.query.filter(
            or_(
                CambioCelular.product_id.in_(p_ids) if p_ids else False,
                CambioCelular.nuevo_product_id.in_(p_ids) if p_ids else False
            )
        ).all()
        for cmb in cambios_q:
            if cmb.product_id in p_ids:
                eventos.append({
                    'tipo': 'CAMBIO_SALIDA',
                    'titulo': f'Salida en Cambio (Cambio #{cmb.id})',
                    'fecha': cmb.fecha_registro,
                    'icono': 'fa-solid fa-right-left text-warning',
                    'badge_color': 'bg-warning text-dark',
                    'detalles': {
                        'Cambio': f"#{cmb.id}",
                        'Persona Receptora': cmb.persona_nombre,
                        'Documento': cmb.persona_documento or 'N/A',
                        'Teléfono': cmb.persona_telefono or 'N/A',
                        'Estado': cmb.estado,
                        'Registrado Por': cmb.usuario.nombre if cmb.usuario else 'N/A',
                        'Observaciones': cmb.observaciones or 'Sin notas'
                    }
                })
                if cmb.fecha_resolucion and cmb.estado in ('DEVUELTO', 'COMPLETADO', 'ANULADO'):
                    if cmb.estado == 'DEVUELTO':
                        icono_cmb = 'fa-solid fa-rotate-left text-primary'
                        badge_cmb = 'bg-primary text-white'
                        res_cmb = 'Devuelto al Inventario'
                    elif cmb.estado == 'ANULADO':
                        icono_cmb = 'fa-solid fa-ban text-danger'
                        badge_cmb = 'bg-danger text-white'
                        res_cmb = 'Cambio anulado (movimientos revertidos)'
                    else:
                        icono_cmb = 'fa-solid fa-check text-success'
                        badge_cmb = 'bg-success text-white'
                        res_cmb = 'Completado con otro equipo'
                    eventos.append({
                        'tipo': 'CAMBIO_RESOLUCION',
                        'titulo': f'Resolución Cambio #{cmb.id}: {cmb.estado}',
                        'fecha': cmb.fecha_resolucion,
                        'icono': icono_cmb,
                        'badge_color': badge_cmb,
                        'detalles': {
                            'Resultado': res_cmb,
                            'Equipo Recibido': f"{cmb.nuevo_producto.nombre} (IMEI: {cmb.nuevo_producto.imei or 'N/A'})" if cmb.nuevo_producto else 'N/A',
                            'Resuelto Por': cmb.resuelto_por.nombre if cmb.resuelto_por else 'N/A'
                        }
                    })
            if cmb.nuevo_product_id and cmb.nuevo_product_id in p_ids:
                eventos.append({
                    'tipo': 'CAMBIO_INGRESO',
                    'titulo': f'Ingreso al Inventario por Cambio #{cmb.id}',
                    'fecha': cmb.fecha_resolucion or cmb.fecha_registro,
                    'icono': 'fa-solid fa-box-open text-success',
                    'badge_color': 'bg-success text-white',
                    'detalles': {
                        'Cambio Origen': f"#{cmb.id}",
                        'Persona': cmb.persona_nombre,
                        'Equipo Entregado': cmb.producto.nombre if cmb.producto else 'N/A',
                        'Recibido Por': cmb.resuelto_por.nombre if cmb.resuelto_por else 'N/A'
                    }
                })

        # 8. Buscar Reingresos, Ajustes y Movimientos de Stock (StockAdjustment)
        if p_ids:
            from models import User
            ajustes_q = StockAdjustment.query.filter(StockAdjustment.product_id.in_(p_ids)).all()
            for aj in ajustes_q:
                adm = User.query.get(aj.admin_id) if aj.admin_id else None
                es_reingreso = any(k in (aj.tipo_movimiento or '').lower() for k in ['reingreso', 'devoluc', 'anulac', 'retorno', 'ingreso'])
                eventos.append({
                    'tipo': 'REINGRESO' if es_reingreso else 'MOVIMIENTO_STOCK',
                    'titulo': aj.tipo_movimiento or 'Movimiento de Stock',
                    'fecha': aj.fecha_ajuste,
                    'icono': 'fa-solid fa-rotate-left text-info' if es_reingreso else 'fa-solid fa-sliders text-secondary',
                    'badge_color': 'bg-info text-dark' if es_reingreso else 'bg-secondary text-white',
                    'detalles': {
                        'Movimiento': aj.tipo_movimiento or 'Ajuste',
                        'Stock Anterior': aj.stock_anterior,
                        'Stock Nuevo': aj.stock_nuevo,
                        'Responsable': adm.nombre if adm else 'Sistema'
                    }
                })

        # Ordenar eventos cronológicamente (de más antiguo a más reciente)
        eventos.sort(key=lambda x: x['fecha'] if x['fecha'] else datetime.min)

    return render_template('celulares/trazabilidad.html',
                           imei=clean_imei,
                           producto_info=producto_info,
                           eventos=eventos)


def _verificar_acceso_cambios():
    return current_user.rol in ['admin', 'vendedor']


@celulares_bp.route('/cambios', methods=['GET'])
@login_required
def cambios():
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    en_espera = CambioCelular.query.filter_by(estado='EN_ESPERA').order_by(CambioCelular.fecha_registro.desc()).all()
    historial = CambioCelular.query.filter(CambioCelular.estado != 'EN_ESPERA').order_by(CambioCelular.fecha_resolucion.desc()).limit(100).all()

    celulares_activos = Product.query.filter(
        Product.tipo_inventario == 'celulares',
        Product.cantidad_stock > 0,
        ~Product.maneos.any(Maneo.estado == 'PENDIENTE')
    ).order_by(Product.fecha_creacion.desc()).all()

    return render_template(
        'celulares/cambios.html',
        en_espera=en_espera,
        historial=historial,
        celulares_activos=celulares_activos
    )


@celulares_bp.route('/cambios/nuevo', methods=['POST'])
@login_required
def nuevo_cambio():
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    product_id = request.form.get('product_id')
    persona_nombre = request.form.get('persona_nombre', '').strip()
    persona_documento = request.form.get('persona_documento', '').strip() or None
    persona_telefono = request.form.get('persona_telefono', '').strip() or None
    observaciones = request.form.get('observaciones', '').strip() or None

    if not product_id or not str(product_id).isdigit() or not persona_nombre:
        flash('Debes seleccionar un celular del inventario activo e indicar la persona que lo recibe.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    producto = Product.query.with_for_update().get(int(product_id))
    if not producto or producto.tipo_inventario != 'celulares':
        flash('El celular seleccionado no existe en el inventario de celulares.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    if producto.cantidad_stock < 1 or producto.maneo_activo:
        flash('El celular seleccionado ya no está disponible en stock.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    try:
        stock_anterior = producto.cantidad_stock
        producto.cantidad_stock -= 1

        nuevo_reg = CambioCelular(
            product_id=producto.id,
            persona_nombre=persona_nombre,
            persona_documento=persona_documento,
            persona_telefono=persona_telefono,
            observaciones=observaciones,
            estado='EN_ESPERA',
            usuario_id=current_user.id
        )
        db.session.add(nuevo_reg)
        db.session.flush()

        ajuste = StockAdjustment(
            product_id=producto.id,
            admin_id=current_user.id,
            tipo_movimiento=f"Salida por Cambio #{nuevo_reg.id} ({persona_nombre})",
            stock_anterior=stock_anterior,
            stock_nuevo=producto.cantidad_stock
        )
        db.session.add(ajuste)
        db.session.commit()
        flash(f'Cambio #{nuevo_reg.id} registrado. "{producto.nombre}" quedó en lista de espera.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el cambio: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.cambios'))

@celulares_bp.route('/cambios/devolver/<int:id>', methods=['POST'])
@login_required
def devolver_cambio(id):
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    cambio = CambioCelular.query.get_or_404(id)
    if cambio.estado != 'EN_ESPERA':
        flash('Este registro de cambio ya fue resuelto anteriormente.', 'warning')
        return redirect(url_for('celulares_bp.cambios'))
    producto = Product.query.with_for_update().get(cambio.product_id)
    if not producto:
        flash('No se encontró el celular asociado en la base de datos.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    if producto.maneo_activo:
        flash('El celular tiene un maneo pendiente y no puede devolverse aquí.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    if producto.cantidad_stock > 0:
        flash('El celular ya figura con stock activo en el inventario.', 'warning')
        return redirect(url_for('celulares_bp.cambios'))
    try:
        stock_anterior = producto.cantidad_stock
        producto.cantidad_stock = 1

        ajuste = StockAdjustment(
            product_id=producto.id,
            admin_id=current_user.id,
            tipo_movimiento=f"Devolución de Cambio #{cambio.id}",
            stock_anterior=stock_anterior,
            stock_nuevo=1
        )
        db.session.add(ajuste)

        cambio.estado = 'DEVUELTO'
        cambio.fecha_resolucion = obtener_hora_bogota()
        cambio.resuelto_por_id = current_user.id
        db.session.commit()
        flash(f'Celular "{producto.nombre}" devuelto al inventario activo exitosamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al devolver el celular al inventario: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.cambios'))

@celulares_bp.route('/cambios/dar-otro/<int:id>', methods=['POST'])
@login_required
def dar_otro_cambio(id):
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    cambio = CambioCelular.query.get_or_404(id)
    if cambio.estado != 'EN_ESPERA':
        flash('Este registro de cambio ya fue resuelto anteriormente.', 'warning')
        return redirect(url_for('celulares_bp.cambios'))
    marca = request.form.get('marca', '').strip()
    modelo_celular = request.form.get('modelo_celular', '').strip()
    color = request.form.get('color', '').strip()
    bateria = request.form.get('bateria', '').strip()
    memoria = request.form.get('memoria', '').strip()
    imei = request.form.get('imei', '').strip() or None
    imei2 = request.form.get('imei2', '').strip() or None
    proveedor = request.form.get('proveedor', '').strip()
    inventario_txt = request.form.get('inventario', '').strip()
    tipo_dispositivo = request.form.get('tipo_dispositivo', 'Celular').strip()

    if not marca or not modelo_celular or not imei:
        flash('Marca, referencia e IMEI 1 son obligatorios para ingresar el nuevo dispositivo.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))
    try:
        if imei:
            existente = Product.query.filter_by(imei=imei).first()
            if existente:
                if existente.cantidad_stock > 0:
                    flash(f'El IMEI "{imei}" ya se encuentra activo en el inventario ({existente.nombre}).', 'danger')
                    return redirect(url_for('celulares_bp.cambios'))
                existente.imei = f"{imei}-OLD-{existente.id}"
                db.session.flush()

        precio_costo_str = request.form.get('precio_costo', '0').replace(',', '').replace('.', '').strip()
        precio_sugerido_str = request.form.get('precio_sugerido', '0').replace(',', '').replace('.', '').strip()
        precio_minimo_str = request.form.get('precio_minimo', '0').replace(',', '').replace('.', '').strip()

        if tipo_dispositivo and tipo_dispositivo != 'Otro':
            nombre_completo = f"{tipo_dispositivo} {marca} {modelo_celular} {color} {memoria}".strip()
        else:
            nombre_completo = f"{marca} {modelo_celular} {color} {memoria}".strip()

        sku_base = f"CMB-{cambio.id}-{datetime.now().strftime('%Y%m%d%H%M%S')}"

        imagen_filename = None
        if 'imagen' in request.files:
            file = request.files['imagen']
            if file and file.filename != '':
                filename = secure_filename(file.filename)
                filename = f"{datetime.now().strftime('%Y%m%d%H%M%S')}_{filename}"
                upload_folder = current_app.config['UPLOAD_FOLDER']
                if not os.path.exists(upload_folder):
                    os.makedirs(upload_folder)
                file.save(os.path.join(upload_folder, filename))
                imagen_filename = filename

        nuevo = Product(
            nombre=nombre_completo,
            sku=sku_base,
            tipo_inventario='celulares',
            cantidad_stock=1,
            precio_costo=float(precio_costo_str) if precio_costo_str else 0.0,
            precio_minimo=float(precio_minimo_str) if precio_minimo_str else 0.0,
            precio_sugerido=float(precio_sugerido_str) if precio_sugerido_str else 0.0,
            marca=marca,
            modelo_celular=modelo_celular,
            color=color,
            bateria=bateria,
            memoria=memoria,
            imei=imei,
            imei2=imei2,
            proveedor=proveedor,
            inventario=inventario_txt,
            imagen=imagen_filename
        )
        db.session.add(nuevo)
        db.session.flush()

        ajuste = StockAdjustment(
            product_id=nuevo.id,
            admin_id=current_user.id,
            tipo_movimiento=f"Ingreso por Cambio #{cambio.id} ({cambio.persona_nombre})",
            stock_anterior=0,
            stock_nuevo=1
        )
        db.session.add(ajuste)

        cambio.nuevo_product_id = nuevo.id
        cambio.estado = 'COMPLETADO'
        cambio.fecha_resolucion = obtener_hora_bogota()
        cambio.resuelto_por_id = current_user.id

        db.session.commit()
        flash(f'Cambio #{cambio.id} completado. "{nuevo.nombre}" ingresó al inventario activo.', 'success')
    except IntegrityError:
        db.session.rollback()
        flash(f'El IMEI "{imei}" ya existe registrado en la base de datos.', 'danger')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al registrar el nuevo celular del cambio: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.cambios'))


@celulares_bp.route('/cambios/editar/<int:id>', methods=['POST'])
@login_required
def editar_cambio(id):
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    cambio = CambioCelular.query.get_or_404(id)
    persona_nombre = request.form.get('persona_nombre', '').strip()
    persona_documento = request.form.get('persona_documento', '').strip() or None
    persona_telefono = request.form.get('persona_telefono', '').strip() or None
    observaciones = request.form.get('observaciones', '').strip() or None

    if not persona_nombre:
        flash('El nombre de la persona es obligatorio.', 'danger')
        return redirect(url_for('celulares_bp.cambios'))

    try:
        cambio.persona_nombre = persona_nombre
        cambio.persona_documento = persona_documento
        cambio.persona_telefono = persona_telefono
        cambio.observaciones = observaciones
        db.session.commit()
        flash(f'Cambio #{cambio.id} actualizado correctamente.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al actualizar el cambio: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.cambios'))


@celulares_bp.route('/cambios/anular/<int:id>', methods=['POST'])
@login_required
def anular_cambio(id):
    if not _verificar_acceso_cambios():
        flash('Acceso denegado.', 'danger')
        return redirect(url_for('index'))

    cambio = CambioCelular.query.get_or_404(id)
    if cambio.estado == 'EN_ESPERA':
        flash('Este cambio sigue en lista de espera; usa "Devolver al Inventario".', 'warning')
        return redirect(url_for('celulares_bp.cambios'))
    if cambio.estado == 'ANULADO':
        flash('Este cambio ya fue anulado anteriormente.', 'warning')
        return redirect(url_for('celulares_bp.cambios'))

    estado_anterior = cambio.estado
    try:
        if estado_anterior == 'COMPLETADO':
            producto = Product.query.with_for_update().get(cambio.product_id) if cambio.product_id else None
            nuevo_prod = Product.query.with_for_update().get(cambio.nuevo_product_id) if cambio.nuevo_product_id else None

            if producto:
                if producto.maneo_activo:
                    db.session.rollback()
                    flash(f'No se puede anular: el equipo original "{producto.nombre}" tiene un Maneo pendiente.', 'danger')
                    return redirect(url_for('celulares_bp.cambios'))
                if producto.cantidad_stock > 0:
                    db.session.rollback()
                    flash(f'No se puede anular: el equipo original "{producto.nombre}" ya figura con stock activo ({producto.cantidad_stock}).', 'warning')
                    return redirect(url_for('celulares_bp.cambios'))

            if nuevo_prod:
                if nuevo_prod.maneo_activo:
                    db.session.rollback()
                    flash(f'No se puede anular: el equipo ingresado "{nuevo_prod.nombre}" tiene un Maneo pendiente.', 'danger')
                    return redirect(url_for('celulares_bp.cambios'))
                if nuevo_prod.cantidad_stock < 1:
                    db.session.rollback()
                    flash(f'No se puede anular: el equipo ingresado "{nuevo_prod.nombre}" ya fue vendido o retirado del inventario.', 'danger')
                    return redirect(url_for('celulares_bp.cambios'))
                sop_activo = SoporteTecnico.query.filter(
                    SoporteTecnico.product_id == nuevo_prod.id,
                    SoporteTecnico.estado != 'DEVUELTO'
                ).first()
                if sop_activo:
                    db.session.rollback()
                    flash(f'No se puede anular: el equipo ingresado "{nuevo_prod.nombre}" está actualmente en Soporte Técnico #{sop_activo.id}.', 'danger')
                    return redirect(url_for('celulares_bp.cambios'))

            if producto:
                stock_ant = producto.cantidad_stock
                producto.cantidad_stock = 1
                db.session.add(StockAdjustment(
                    product_id=producto.id,
                    admin_id=current_user.id,
                    tipo_movimiento=f"Anulación de Cambio #{cambio.id} (Reingreso equipo entregado)",
                    stock_anterior=stock_ant,
                    stock_nuevo=1
                ))

            if nuevo_prod:
                stock_ant_n = nuevo_prod.cantidad_stock
                nuevo_prod.cantidad_stock = 0
                db.session.add(StockAdjustment(
                    product_id=nuevo_prod.id,
                    admin_id=current_user.id,
                    tipo_movimiento=f"Anulación de Cambio #{cambio.id} (Salida equipo ingresado)",
                    stock_anterior=stock_ant_n,
                    stock_nuevo=0
                ))

        cambio.estado = 'ANULADO'
        cambio.fecha_resolucion = obtener_hora_bogota()
        cambio.resuelto_por_id = current_user.id
        db.session.commit()
        flash(f'Cambio #{cambio.id} anulado exitosamente. Movimientos de inventario revertidos.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Error al anular el cambio: {str(e)}', 'danger')

    return redirect(url_for('celulares_bp.cambios'))


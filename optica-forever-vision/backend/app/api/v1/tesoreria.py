from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.deps import get_current_user, require_roles
from app.core.db import get_db
from app.core.metodos_pago import validar_metodo_cuenta
from app.core.numeradores import siguiente_numero
from app.models.cxp_item import CxPItem
from app.models.tesoreria import CuentaBancaria, Cobro, CuentaPorPagar, Egreso, Transferencia
from app.models.venta import Venta
from app.models.user import User
from app.schemas.tesoreria import (
    CobroCreate, CobroOut, CobroUpdate,
    CuentaBancariaCreate, CuentaBancariaOut,
    CxPCreate, CxPOut, CxPPago, CxPPagoMultiple,
    EgresoCreate, EgresoOut, EgresoUpdate,
    TransferenciaCreate, TransferenciaOut,
)

router = APIRouter(tags=["tesoreria"])


# ── Cuentas bancarias ──────────────────────────────────────────────────────────

@router.get("/cuentas-bancarias", response_model=list[CuentaBancariaOut])
def listar_cuentas(db: Session = Depends(get_db), _: User = Depends(get_current_user)):
    return db.execute(select(CuentaBancaria).order_by(CuentaBancaria.nombre)).scalars().all()


@router.post("/cuentas-bancarias", response_model=CuentaBancariaOut, status_code=201)
def crear_cuenta(
    data: CuentaBancariaCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cuenta = CuentaBancaria(
        nombre=data.nombre,
        tipo=data.tipo,
        saldo_actual=data.saldo_inicial,
        activa=True,
    )
    db.add(cuenta)
    db.commit()
    db.refresh(cuenta)
    return cuenta


@router.put("/cuentas-bancarias/{cid}", response_model=CuentaBancariaOut)
def actualizar_cuenta(
    cid: int,
    data: CuentaBancariaCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cuenta = db.get(CuentaBancaria, cid)
    if not cuenta:
        raise HTTPException(404, detail="Cuenta no encontrada")
    cuenta.nombre = data.nombre
    cuenta.tipo = data.tipo
    db.commit()
    db.refresh(cuenta)
    return cuenta


@router.delete("/cuentas-bancarias/{cid}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_cuenta(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cuenta = db.get(CuentaBancaria, cid)
    if not cuenta:
        raise HTTPException(404, detail="Cuenta no encontrada")
    if float(cuenta.saldo_actual) != 0:
        raise HTTPException(
            status_code=409,
            detail=f"La cuenta tiene saldo de {float(cuenta.saldo_actual):.2f} — transfiere el saldo a otra cuenta antes de eliminarla",
        )
    cuenta.activa = False
    db.commit()


def _recalcular_estado_venta(db: Session, venta_id: int | None) -> None:
    if not venta_id:
        return
    venta = db.get(Venta, venta_id)
    if not venta or venta.estado == "anulado":
        return
    total_cobrado = db.execute(
        select(func.coalesce(func.sum(Cobro.monto), 0)).where(Cobro.venta_id == venta_id)
    ).scalar_one()
    venta.estado = "cobrado" if float(total_cobrado) >= float(venta.total) else "pendiente"


# ── Cobros ─────────────────────────────────────────────────────────────────────

@router.get("/cobros", response_model=list[CobroOut])
def listar_cobros(
    desde: date | None = None,
    hasta: date | None = None,
    cuenta_id: int | None = None,
    venta_id: int | None = None,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    stmt = select(Cobro).order_by(Cobro.fecha.desc(), Cobro.id.desc())
    if desde:
        stmt = stmt.where(Cobro.fecha >= desde)
    if hasta:
        stmt = stmt.where(Cobro.fecha <= hasta)
    if cuenta_id:
        stmt = stmt.where(Cobro.cuenta_bancaria_id == cuenta_id)
    if venta_id:
        stmt = stmt.where(Cobro.venta_id == venta_id)
    return db.execute(stmt.offset(skip).limit(limit)).scalars().all()


@router.post("/cobros", response_model=CobroOut, status_code=status.HTTP_201_CREATED)
def crear_cobro(
    data: CobroCreate,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero", "vendedor")),
):
    if data.monto <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser positivo")

    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if not cuenta:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    validar_metodo_cuenta(cuenta, data.metodo_pago, es_ingreso=True)

    numero = siguiente_numero(db, "numerador_cobro", "COB")
    cobro = Cobro(numero=numero, usuario_id=current.id, **data.model_dump())
    db.add(cobro)

    cuenta.saldo_actual = float(cuenta.saldo_actual) + data.monto

    # Actualizar estado de la venta si aplica
    if data.venta_id:
        venta = db.get(Venta, data.venta_id)
        if venta and venta.estado == "pendiente":
            db.flush()
            total_cobrado = db.execute(
                select(func.coalesce(func.sum(Cobro.monto), 0))
                .where(Cobro.venta_id == data.venta_id)
            ).scalar_one()
            if float(total_cobrado) >= float(venta.total):
                venta.estado = "cobrado"

    db.commit()
    db.refresh(cobro)
    return cobro


@router.delete("/cobros/{cid}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_cobro(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cobro = db.get(Cobro, cid)
    if not cobro:
        raise HTTPException(status_code=404, detail="Cobro no encontrado")
    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == cobro.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if cuenta:
        cuenta.saldo_actual = float(cuenta.saldo_actual) - float(cobro.monto)
    venta_id = cobro.venta_id
    db.delete(cobro)
    db.flush()
    _recalcular_estado_venta(db, venta_id)
    db.commit()


@router.put("/cobros/{cid}", response_model=CobroOut)
def actualizar_cobro(
    cid: int,
    data: CobroUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cobro = db.get(Cobro, cid)
    if not cobro:
        raise HTTPException(status_code=404, detail="Cobro no encontrado")

    monto_viejo = float(cobro.monto)
    monto_nuevo = data.monto if data.monto is not None else monto_viejo
    if monto_nuevo <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser positivo")
    cuenta_nueva_id = data.cuenta_bancaria_id or cobro.cuenta_bancaria_id
    metodo_nuevo = data.metodo_pago or cobro.metodo_pago

    ids = sorted({cobro.cuenta_bancaria_id, cuenta_nueva_id})
    cuentas = {
        c.id: c for c in db.execute(
            select(CuentaBancaria).where(CuentaBancaria.id.in_(ids)).order_by(CuentaBancaria.id).with_for_update()
        ).scalars()
    }
    cuenta_nueva = cuentas.get(cuenta_nueva_id)
    if not cuenta_nueva:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    if cuenta_nueva_id != cobro.cuenta_bancaria_id or metodo_nuevo != cobro.metodo_pago:
        validar_metodo_cuenta(cuenta_nueva, metodo_nuevo, es_ingreso=True)

    cuenta_vieja = cuentas.get(cobro.cuenta_bancaria_id)
    if cuenta_vieja:
        cuenta_vieja.saldo_actual = float(cuenta_vieja.saldo_actual) - monto_viejo
    cuenta_nueva.saldo_actual = float(cuenta_nueva.saldo_actual) + monto_nuevo

    cobro.cuenta_bancaria_id = cuenta_nueva_id
    cobro.monto = monto_nuevo
    cobro.metodo_pago = metodo_nuevo
    if data.fecha is not None:
        cobro.fecha = data.fecha
    if data.concepto is not None:
        cobro.concepto = data.concepto
    if data.referencia is not None:
        cobro.referencia = data.referencia or None
    if data.notas is not None:
        cobro.notas = data.notas or None

    db.flush()
    _recalcular_estado_venta(db, cobro.venta_id)
    db.commit()
    db.refresh(cobro)
    return cobro


# ── Egresos ────────────────────────────────────────────────────────────────────

@router.get("/egresos", response_model=list[EgresoOut])
def listar_egresos(
    desde: date | None = None,
    hasta: date | None = None,
    categoria: str | None = None,
    cuenta_id: int | None = None,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    stmt = select(Egreso).order_by(Egreso.fecha.desc(), Egreso.id.desc())
    if desde:
        stmt = stmt.where(Egreso.fecha >= desde)
    if hasta:
        stmt = stmt.where(Egreso.fecha <= hasta)
    if categoria:
        stmt = stmt.where(Egreso.categoria == categoria)
    if cuenta_id:
        stmt = stmt.where(Egreso.cuenta_bancaria_id == cuenta_id)
    return db.execute(stmt.offset(skip).limit(limit)).scalars().all()


@router.post("/egresos", response_model=EgresoOut, status_code=status.HTTP_201_CREATED)
def crear_egreso(
    data: EgresoCreate,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero")),
):
    if data.monto <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser positivo")

    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if not cuenta:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    validar_metodo_cuenta(cuenta, data.metodo_pago, es_ingreso=False)
    if float(cuenta.saldo_actual) < data.monto:
        raise HTTPException(status_code=422, detail=f"Saldo insuficiente en {cuenta.nombre} — disponible: ${float(cuenta.saldo_actual):.2f}")

    numero = siguiente_numero(db, "numerador_egreso", "EGR")
    egreso = Egreso(numero=numero, usuario_id=current.id, **data.model_dump())
    db.add(egreso)

    cuenta.saldo_actual = float(cuenta.saldo_actual) - data.monto

    db.commit()
    db.refresh(egreso)
    return egreso


@router.delete("/egresos/{eid}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_egreso(
    eid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    egreso = db.get(Egreso, eid)
    if not egreso:
        raise HTTPException(status_code=404, detail="Egreso no encontrado")
    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == egreso.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if cuenta:
        cuenta.saldo_actual = float(cuenta.saldo_actual) + float(egreso.monto)
    if egreso.cxp_id:
        cxp = db.get(CuentaPorPagar, egreso.cxp_id)
        if cxp:
            cxp.monto_pagado = max(0.0, float(cxp.monto_pagado) - float(egreso.monto))
            cxp.estado = "pendiente" if float(cxp.monto_pagado) <= 0.01 else "parcial"
    db.delete(egreso)
    db.commit()


@router.put("/egresos/{eid}", response_model=EgresoOut)
def actualizar_egreso(
    eid: int,
    data: EgresoUpdate,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    egreso = db.get(Egreso, eid)
    if not egreso:
        raise HTTPException(status_code=404, detail="Egreso no encontrado")

    monto_viejo = float(egreso.monto)
    monto_nuevo = data.monto if data.monto is not None else monto_viejo
    if monto_nuevo <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser positivo")
    if egreso.cxp_id and abs(monto_nuevo - monto_viejo) > 0.001:
        raise HTTPException(
            status_code=409,
            detail="Este egreso es el pago de una cuenta por pagar: no se puede cambiar el monto. Elimínalo y registra el pago de nuevo",
        )
    cuenta_nueva_id = data.cuenta_bancaria_id or egreso.cuenta_bancaria_id
    metodo_nuevo = data.metodo_pago or egreso.metodo_pago

    ids = sorted({egreso.cuenta_bancaria_id, cuenta_nueva_id})
    cuentas = {
        c.id: c for c in db.execute(
            select(CuentaBancaria).where(CuentaBancaria.id.in_(ids)).order_by(CuentaBancaria.id).with_for_update()
        ).scalars()
    }
    cuenta_nueva = cuentas.get(cuenta_nueva_id)
    if not cuenta_nueva:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    if cuenta_nueva_id != egreso.cuenta_bancaria_id or metodo_nuevo != egreso.metodo_pago:
        validar_metodo_cuenta(cuenta_nueva, metodo_nuevo, es_ingreso=False)

    cuenta_vieja = cuentas.get(egreso.cuenta_bancaria_id)
    if cuenta_vieja:
        cuenta_vieja.saldo_actual = float(cuenta_vieja.saldo_actual) + monto_viejo
    cuenta_nueva.saldo_actual = float(cuenta_nueva.saldo_actual) - monto_nuevo

    egreso.cuenta_bancaria_id = cuenta_nueva_id
    egreso.monto = monto_nuevo
    egreso.metodo_pago = metodo_nuevo
    if data.fecha is not None:
        egreso.fecha = data.fecha
    if data.categoria is not None:
        egreso.categoria = data.categoria
    if data.concepto is not None:
        egreso.concepto = data.concepto
    if data.referencia is not None:
        egreso.referencia = data.referencia or None
    if data.notas is not None:
        egreso.notas = data.notas or None

    db.commit()
    db.refresh(egreso)
    return egreso


# ── Cuentas por Pagar (Labs) ───────────────────────────────────────────────────

@router.get("/cxp", response_model=list[CxPOut])
def listar_cxp(
    estado: str | None = None,
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    stmt = select(CuentaPorPagar).order_by(CuentaPorPagar.fecha_emision.desc())
    if estado:
        stmt = stmt.where(CuentaPorPagar.estado == estado)
    return db.execute(stmt.offset(skip).limit(limit)).scalars().all()


@router.post("/cxp", response_model=CxPOut, status_code=status.HTTP_201_CREATED)
def crear_cxp(
    data: CxPCreate,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin", "cajero")),
):
    cxp = CuentaPorPagar(**data.model_dump())
    db.add(cxp)
    db.commit()
    db.refresh(cxp)
    return cxp


@router.delete("/cxp/{cid}", status_code=status.HTTP_204_NO_CONTENT)
def eliminar_cxp(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(require_roles("admin")),
):
    cxp = db.get(CuentaPorPagar, cid)
    if not cxp:
        raise HTTPException(status_code=404, detail="CxP no encontrada")
    if float(cxp.monto_pagado) > 0:
        raise HTTPException(status_code=422, detail="No se puede eliminar una CxP con pagos registrados")
    db.delete(cxp)
    db.commit()


@router.post("/cxp/pago-multiple", response_model=list[CxPOut])
def registrar_pago_cxp_multiple(
    data: CxPPagoMultiple,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero")),
):
    """Un solo pago (ej. una transferencia) que cubre varias facturas.

    Se reparte de la factura más antigua a la más reciente; se crea un egreso por
    factura (para poder revertirlo individualmente) con la misma referencia.
    Todo o nada: si algo falla no se registra ningún pago.
    """
    ids = list(dict.fromkeys(data.cxp_ids))
    if not ids:
        raise HTTPException(status_code=422, detail="Selecciona al menos una factura")

    facturas = db.execute(
        select(CuentaPorPagar).where(CuentaPorPagar.id.in_(ids)).with_for_update()
    ).scalars().all()
    if len(facturas) != len(ids):
        raise HTTPException(status_code=404, detail="Alguna de las facturas no existe")
    facturas = sorted(
        (f for f in facturas if f.estado != "pagado"),
        key=lambda f: (f.fecha_emision, f.id),
    )
    if not facturas:
        raise HTTPException(status_code=409, detail="Las facturas seleccionadas ya están pagadas")

    total_pendiente = round(sum(float(f.monto_total) - float(f.monto_pagado) for f in facturas), 2)
    monto = total_pendiente if data.monto is None else round(data.monto, 2)
    if monto <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser mayor a 0")
    if monto > total_pendiente + 0.01:
        raise HTTPException(
            status_code=422,
            detail=f"El monto excede el pendiente de las facturas seleccionadas (${total_pendiente:.2f})",
        )

    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if not cuenta:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    validar_metodo_cuenta(cuenta, data.metodo_pago, es_ingreso=False)
    if float(cuenta.saldo_actual) < monto - 0.001:
        raise HTTPException(status_code=422, detail=f"Saldo insuficiente en {cuenta.nombre} — disponible: ${float(cuenta.saldo_actual):.2f}")

    restante = monto
    pagadas: list[CuentaPorPagar] = []
    for f in facturas:
        if restante <= 0.009:
            break
        aplicar = round(min(restante, float(f.monto_total) - float(f.monto_pagado)), 2)
        if aplicar <= 0:
            continue
        db.add(Egreso(
            numero=siguiente_numero(db, "numerador_egreso", "EGR"),
            cuenta_bancaria_id=data.cuenta_bancaria_id,
            cxp_id=f.id,
            fecha=data.fecha,
            categoria="Bisel y Lunas",
            concepto=f"Pago {f.proveedor} — {f.concepto}",
            monto=aplicar,
            metodo_pago=data.metodo_pago,
            referencia=data.referencia,
            usuario_id=current.id,
        ))
        f.monto_pagado = float(f.monto_pagado) + aplicar
        f.estado = "pagado" if float(f.monto_pagado) >= float(f.monto_total) - 0.01 else "parcial"
        restante = round(restante - aplicar, 2)
        pagadas.append(f)

    cuenta.saldo_actual = float(cuenta.saldo_actual) - monto
    db.commit()
    for f in pagadas:
        db.refresh(f)
    return pagadas


@router.post("/cxp/{cid}/pago", response_model=CxPOut)
def registrar_pago_cxp(
    cid: int,
    data: CxPPago,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero")),
):
    cxp = db.execute(
        select(CuentaPorPagar).where(CuentaPorPagar.id == cid).with_for_update()
    ).scalar_one_or_none()
    if not cxp:
        raise HTTPException(status_code=404, detail="CxP no encontrada")
    if cxp.estado == "pagado":
        raise HTTPException(status_code=409, detail="Esta cuenta ya está completamente pagada")

    pendiente = float(cxp.monto_total) - float(cxp.monto_pagado)
    if data.monto > pendiente + 0.01:
        raise HTTPException(
            status_code=422,
            detail=f"El monto excede el saldo pendiente (${pendiente:.2f})",
        )

    cuenta = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_bancaria_id).with_for_update()
    ).scalar_one_or_none()
    if not cuenta:
        raise HTTPException(status_code=404, detail="Cuenta bancaria no encontrada")
    validar_metodo_cuenta(cuenta, data.metodo_pago, es_ingreso=False)
    if float(cuenta.saldo_actual) < data.monto:
        raise HTTPException(status_code=422, detail=f"Saldo insuficiente en {cuenta.nombre} — disponible: ${float(cuenta.saldo_actual):.2f}")

    numero = siguiente_numero(db, "numerador_egreso", "EGR")
    egreso = Egreso(
        numero=numero,
        cuenta_bancaria_id=data.cuenta_bancaria_id,
        cxp_id=cid,
        fecha=data.fecha,
        categoria="Bisel y Lunas",
        concepto=f"Pago {cxp.proveedor} — {cxp.concepto}",
        monto=data.monto,
        metodo_pago=data.metodo_pago,
        referencia=data.referencia,
        usuario_id=current.id,
    )
    db.add(egreso)

    cuenta.saldo_actual = float(cuenta.saldo_actual) - data.monto
    cxp.monto_pagado = float(cxp.monto_pagado) + data.monto

    if float(cxp.monto_pagado) >= float(cxp.monto_total) - 0.01:
        cxp.estado = "pagado"
    else:
        cxp.estado = "parcial"

    db.commit()
    db.refresh(cxp)
    return cxp


@router.get("/cxp/{cid}/items")
def listar_items_cxp(
    cid: int,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    cxp = db.get(CuentaPorPagar, cid)
    if not cxp:
        raise HTTPException(status_code=404, detail="CxP no encontrada")
    items = db.execute(
        select(CxPItem).where(CxPItem.cxp_id == cid).order_by(CxPItem.id)
    ).scalars().all()
    return [
        {
            "id": it.id,
            "codigo_proveedor": it.codigo_proveedor,
            "descripcion": it.descripcion,
            "cantidad": float(it.cantidad),
            "precio_unitario": float(it.precio_unitario),
            "subtotal": float(it.subtotal),
            "producto_id": it.producto_id,
        }
        for it in items
    ]


@router.post("/cxp/{cid}/items/{item_id}/vincular")
def vincular_item_producto(
    cid: int,
    item_id: int,
    producto_id: int,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero")),
):
    from app.api.v1.sri import _aplicar_entrada_stock

    item = db.execute(
        select(CxPItem).where(CxPItem.id == item_id, CxPItem.cxp_id == cid)
    ).scalar_one_or_none()
    if not item:
        raise HTTPException(status_code=404, detail="Ítem no encontrado")
    ya_tenia_producto = item.producto_id is not None
    item.producto_id = producto_id
    if not ya_tenia_producto:
        cxp = db.get(CuentaPorPagar, cid)
        _aplicar_entrada_stock(db, producto_id, float(item.cantidad), cxp.referencia if cxp else None, current.id)
    db.commit()
    return {"ok": True}


# ── Transferencias entre cuentas ───────────────────────────────────────────────

@router.get("/transferencias", response_model=list[TransferenciaOut])
def listar_transferencias(
    skip: int = 0,
    limit: int = 100,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    return db.execute(
        select(Transferencia).order_by(Transferencia.fecha.desc(), Transferencia.id.desc()).offset(skip).limit(limit)
    ).scalars().all()


@router.post("/transferencias", response_model=TransferenciaOut, status_code=status.HTTP_201_CREATED)
def crear_transferencia(
    data: TransferenciaCreate,
    db: Session = Depends(get_db),
    current: User = Depends(require_roles("admin", "cajero")),
):
    if data.monto <= 0:
        raise HTTPException(status_code=422, detail="El monto debe ser positivo")
    if data.cuenta_origen_id == data.cuenta_destino_id:
        raise HTTPException(status_code=422, detail="Las cuentas de origen y destino deben ser distintas")

    origen = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_origen_id).with_for_update()
    ).scalar_one_or_none()
    if not origen:
        raise HTTPException(status_code=404, detail="Cuenta origen no encontrada")
    total_debito = data.monto + (data.comision or 0)
    if float(origen.saldo_actual) < total_debito:
        raise HTTPException(status_code=422, detail=f"Saldo insuficiente en {origen.nombre}: necesitas ${total_debito:.2f} (${float(origen.saldo_actual):.2f} disponible)")

    destino = db.execute(
        select(CuentaBancaria).where(CuentaBancaria.id == data.cuenta_destino_id).with_for_update()
    ).scalar_one_or_none()
    if not destino:
        raise HTTPException(status_code=404, detail="Cuenta destino no encontrada")

    numero = siguiente_numero(db, "numerador_transferencia", "TRF")
    t = Transferencia(numero=numero, usuario_id=current.id, **data.model_dump())
    db.add(t)

    origen.saldo_actual = float(origen.saldo_actual) - data.monto - data.comision
    destino.saldo_actual = float(destino.saldo_actual) + data.monto

    if data.comision > 0:
        num_eg = siguiente_numero(db, "numerador_egreso", "EG")
        egreso = Egreso(
            numero=num_eg,
            cuenta_bancaria_id=data.cuenta_origen_id,
            fecha=data.fecha,
            categoria="Comisión bancaria",
            concepto=f"Comisión transferencia {numero}" + (f" — {data.concepto}" if data.concepto else ""),
            monto=data.comision,
            metodo_pago="transferencia",
            usuario_id=current.id,
        )
        db.add(egreso)

    db.commit()
    db.refresh(t)
    return t

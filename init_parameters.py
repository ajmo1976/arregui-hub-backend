from sqlmodel import Session, select
from app.db import engine
from app.models.system_models import SystemParameter

def init_parameters():
    parameters = [
        # Account Types
        {"category": "account_type", "name": "Corriente", "value": "Corriente"},
        {"category": "account_type", "name": "Ahorros", "value": "Ahorros"},
        
        # Payment Methods
        {"category": "payment_method", "name": "Transferencia", "value": "Transferencia"},
        {"category": "payment_method", "name": "Efectivo", "value": "Efectivo"},
        {"category": "payment_method", "name": "Cheque", "value": "Cheque"},
        {"category": "payment_method", "name": "Tarjeta", "value": "Tarjeta"},
        
        # Event Status
        {"category": "event_status", "name": "Abierto", "value": "Abierto"},
        {"category": "event_status", "name": "Cancelado", "value": "Cancelado"},
        {"category": "event_status", "name": "Reprogramado", "value": "Reprogramado"},
        {"category": "event_status", "name": "Cerrado", "value": "Cerrado"},
        {"category": "event_status", "name": "Facturado", "value": "Facturado"},
        {"category": "event_status", "name": "Cobrado", "value": "Cobrado"},

        # Inventory Tax
        {"category": "tax_rate", "name": "IVA 16%", "value": "16"},

        # Venezuelan Banks
        {"category": "bank", "name": "Banco de Venezuela", "value": "0102"},
        {"category": "bank", "name": "Banesco", "value": "0134"},
        {"category": "bank", "name": "Mercantil", "value": "0105"},
        {"category": "bank", "name": "BBVA Provincial", "value": "0108"},
        {"category": "bank", "name": "BNC (Banco Nacional de Crédito)", "value": "0191"},
        {"category": "bank", "name": "Banco Exterior", "value": "0115"},
        {"category": "bank", "name": "Bancamiga", "value": "0172"},
        {"category": "bank", "name": "Banplus", "value": "0174"},
        {"category": "bank", "name": "Bancaribe", "value": "0114"},
        {"category": "bank", "name": "Banco Plaza", "value": "0138"},
        {"category": "bank", "name": "Banco Fondo Común (BFC)", "value": "0151"},
        {"category": "bank", "name": "Banco del Tesoro", "value": "0163"},
        {"category": "bank", "name": "Banco Bicentenario", "value": "0175"},
        {"category": "bank", "name": "Banco Venezolano de Crédito", "value": "0104"},
        {"category": "bank", "name": "Bancrecer", "value": "0168"},
        {"category": "bank", "name": "100% Banco", "value": "0156"},
        {"category": "bank", "name": "Banco Activo", "value": "0171"},
        {"category": "bank", "name": "Banco Agrícola de Venezuela", "value": "0166"},
        {"category": "bank", "name": "Banco Caroní", "value": "0128"},
        {"category": "bank", "name": "Sofitasa", "value": "0137"},
    ]
    
    with Session(engine) as session:
        for p in parameters:
            # Check if exists
            existing = session.exec(
                select(SystemParameter).where(
                    SystemParameter.category == p["category"], 
                    SystemParameter.name == p["name"]
                )
            ).first()
            
            if not existing:
                print(f"Adding parameter: {p['category']} - {p['name']}")
                db_obj = SystemParameter(**p)
                session.add(db_obj)
        
        session.commit()
        print("Initialization complete.")

if __name__ == "__main__":
    init_parameters()

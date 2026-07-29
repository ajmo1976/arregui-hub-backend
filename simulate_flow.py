import sys
import os
import uuid
import shutil
import datetime
from sqlmodel import create_engine, Session, select, text
from app.core.config import settings
from app.models.inventory_models import InventoryPurchase, InventoryPayment, InventoryMovement, MovementType, MovementSource

engine = create_engine(str(settings.DATABASE_URL))

def simulate_flow():
    with Session(engine) as session:
        # 1. Create a simulated Purchase
        invoice_num = f"SIM-{uuid.uuid4().hex[:6].upper()}"
        purchase = InventoryPurchase(
            invoice_date=datetime.datetime.utcnow(),
            invoice_number=invoice_num,
            control_number="CTRL-SIM-001",
            provider_id=1, # Alimentos Polar
            total_amount=1500.00,
            amount_paid=0.0,
            currency="USD",
            status="Completada",
            payment_status="Pendiente"
        )
        session.add(purchase)
        session.flush() # Get purchase.id
        
        # 2. Add some items to the purchase (Movements)
        # Item 1: Rice
        item1 = InventoryMovement(
            product_id=1,
            type=MovementType.ENTRADA,
            source=MovementSource.COMPRA,
            quantity=100,
            multiplier=1,
            cost_at_time=7.50,
            tax_percentage=0,
            warehouse_id=1,
            provider_id=1,
            purchase_id=purchase.id,
            observations=f"Simulación de compra {invoice_num}"
        )
        # Item 2: Oil
        item2 = InventoryMovement(
            product_id=2,
            type=MovementType.ENTRADA,
            source=MovementSource.COMPRA,
            quantity=50,
            multiplier=1,
            cost_at_time=15.00,
            tax_percentage=0,
            warehouse_id=1,
            provider_id=1,
            purchase_id=purchase.id,
            observations=f"Simulación de compra {invoice_num}"
        )
        session.add(item1)
        session.add(item2)
        
        # 3. Record a Payment with evidence
        # We'll reuse one of the existing images in static/uploads/payments for the simulation
        existing_images = os.listdir('static/uploads/payments')
        sim_image_url = None
        if existing_images:
            # Copy it to a new file to simulate a new upload
            old_name = existing_images[0]
            ext = os.path.splitext(old_name)[1]
            new_filename = f"sim_proof_{uuid.uuid4().hex}{ext}"
            shutil.copy(f"static/uploads/payments/{old_name}", f"static/uploads/payments/{new_filename}")
            sim_image_url = f"/static/uploads/payments/{new_filename}"
        
        payment = InventoryPayment(
            purchase_id=purchase.id,
            amount=750.00,
            payment_method="Transferencia",
            bank_name="Banesco",
            reference_number="SIM-REF-5522",
            observations="Abono parcial de simulación",
            payment_date=datetime.datetime.utcnow(),
            proof_image_url=sim_image_url,
            currency="USD"
        )
        session.add(payment)
        
        # Update purchase
        purchase.amount_paid = 750.00
        purchase.payment_status = "Parcial"
        session.add(purchase)
        
        session.commit()
        print(f"Flow simulated successfully! New Invoice: {invoice_num}")

if __name__ == "__main__":
    simulate_flow()

import re

with open("app/api/v1/services.py", "r") as f:
    content = f.read()

if "SystemParameter" not in content:
    content = content.replace(
        "from app.models.service_models import (",
        "from app.models.system_models import SystemParameter\nfrom app.models.service_models import ("
    )

create_event_match = re.search(r'def create_service_event\(.*?\):.*?# Create the main event\n(.*?)    session.commit\(\)', content, re.DOTALL)
if create_event_match and "iva_percentage=" not in create_event_match.group(0):
    iva_logic = """    # Fetch current IVA
    iva_param = session.exec(select(SystemParameter).where(SystemParameter.name == 'IVA', SystemParameter.category == 'taxes', SystemParameter.is_active == True)).first()
    iva_percentage = float(iva_param.value) if iva_param and iva_param.value else 0.0

    # Create the main event
"""
    new_create = create_event_match.group(0).replace("    # Create the main event\n", iva_logic)
    new_create = new_create.replace("created_by=current_user.id", "created_by=current_user.id,\n        iva_percentage=iva_percentage")
    content = content.replace(create_event_match.group(0), new_create)

after_details = """    session.commit()
    session.refresh(db_event)

    # Send Notification Email"""
recalc_logic = """    session.commit()
    session.refresh(db_event)

    subtotal = sum(d.estimated_amount for d in db_event.details)
    db_event.total_amount = subtotal * (1 + (db_event.iva_percentage / 100))
    session.add(db_event)
    session.commit()
    session.refresh(db_event)

    # Send Notification Email"""
content = content.replace(after_details, recalc_logic)

with open("app/api/v1/services.py", "w") as f:
    f.write(content)

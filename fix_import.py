with open("app/api/v1/services.py", "r") as f:
    content = f.read()

import_statement = "from app.models.system_models import SystemParameter"
if import_statement not in content:
    content = content.replace(
        "from app.models.service_models import (",
        import_statement + "\nfrom app.models.service_models import ("
    )
    with open("app/api/v1/services.py", "w") as f:
        f.write(content)

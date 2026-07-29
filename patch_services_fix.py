import re

with open("app/api/v1/services.py", "r") as f:
    content = f.read()

# Fix the query for IVA in create_service_event
old_query = "SystemParameter.name == 'IVA', SystemParameter.category == 'taxes'"
new_query = "SystemParameter.name.ilike('%IVA%'), SystemParameter.category == 'tax_rate'"

content = content.replace(old_query, new_query)

with open("app/api/v1/services.py", "w") as f:
    f.write(content)

import sys
import os
# Add the app directory to sys.path
sys.path.append(os.path.join(os.path.dirname(__file__)))

from app.db import init_db
from app.models import user_models, inventory_models, restaurante_models

if __name__ == "__main__":
    print("Initializing tables in 'arregui_hub' database...")
    init_db()
    print("Tables initialized successfully.")

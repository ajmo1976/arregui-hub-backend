import sys
import os

# Add backend to path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from app.services.exchange_service import BCVScraper

def test_scraper():
    print("🔍 Probando scraper del BCV...")
    rate = BCVScraper.fetch_rate()
    if rate:
        print(f"✅ Tasa obtenida: {rate} VES/USD")
    else:
        print("❌ No se pudo obtener la tasa. Es posible que la estructura del BCV haya cambiado o haya un bloqueo.")

if __name__ == "__main__":
    test_scraper()

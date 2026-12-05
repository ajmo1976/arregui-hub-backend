import urllib.request
import re
from datetime import date
from sqlmodel import Session, select
from ..models.currency_models import ExchangeRate

class BCVScraper:
    URL = "https://www.bcv.org.ve/"
    
    @classmethod
    def fetch_rate(cls):
        """
        Fetches the current USD rate from BCV by scraping the official website,
        falling back to DolarApi if it fails.
        """
        import json
        
        # 1. Try website scraping first (authoritative and real-time)
        try:
            headers = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'}
            req = urllib.request.Request(cls.URL, headers=headers)
            
            with urllib.request.urlopen(req, timeout=10) as response:  # nosec B310
                html = response.read().decode('utf-8')
                
                # Look for the dollar rate section, supporting tags like <strong class="strong-tb">
                match = re.search(r'id="dolar".*?<strong[^>]*?>\s*([\d,.]+)\s*</strong>', html, re.DOTALL)
                if match:
                    rate_str = match.group(1).replace(',', '.')
                    return float(rate_str)
                
                # Fallback: search for VES/USD pattern
                match = re.search(r'USD.*?([\d,.]+)', html)
                if match:
                    rate_str = match.group(1).replace(',', '.')
                    return float(rate_str)
                    
        except Exception as e:
            print(f"Error fetching BCV rate from website: {e}")

        # 2. Try DolarApi API as fallback
        try:
            req = urllib.request.Request("https://ve.dolarapi.com/v1/dolares/oficial")
            req.add_header('User-Agent', 'Mozilla/5.0')
            with urllib.request.urlopen(req, timeout=10) as response:  # nosec B310
                data = json.loads(response.read().decode('utf-8'))
                if "promedio" in data and data["promedio"]:
                    return float(data["promedio"])
        except Exception as e:
            print(f"Error fetching BCV rate from API: {e}")
            
        return None

def sync_bcv_rate(session: Session):
    """
    Syncs the current BCV rate to the database.
    Fetches the absolutely latest record. If it exists, updates it. 
    If not, or if it's from yesterday (and no future record exists), creates a new one for today.
    """
    from sqlmodel import desc
    today = date.today()
    existing = session.exec(select(ExchangeRate).order_by(desc(ExchangeRate.rate_date))).first()
    
    rate = BCVScraper.fetch_rate()
    if rate:
        # If there's a record and its date is today or in the future (due to UTC differences), update it
        if existing and existing.rate_date >= today:
            if existing.rate_value != rate:
                existing.rate_value = rate
                existing.source = "BCV"
                from datetime import datetime
                existing.updated_at = datetime.now()
                session.add(existing)
                session.commit()
                session.refresh(existing)
            return existing
        elif existing and existing.rate_date == today:
             # Just in case
             pass
        else:
            new_rate = ExchangeRate(
                rate_date=today,
                rate_value=rate,
                source="BCV"
            )
            session.add(new_rate)
            session.commit()
            session.refresh(new_rate)
            return new_rate
            
    return existing


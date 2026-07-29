from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from .services.exchange_service import sync_bcv_rate
from .db import engine
from sqlmodel import Session
import logging

# Configure small logger for scheduler
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("scheduler")

def scheduled_bcv_sync():
    """
    Task to sync BCV rates.
    """
    logger.info("Executing scheduled BCV rate sync...")
    try:
        with Session(engine) as session:
            rate = sync_bcv_rate(session)
            if rate:
                logger.info(f"Successfully synced BCV rate: {rate.rate_value}")
            else:
                logger.warning("BCV sync executed but no new rate was saved (possibly already exists).")
    except Exception as e:
        logger.error(f"Error in scheduled BCV sync: {e}")

def setup_scheduler():
    """
    Initializes the background scheduler.
    """
    scheduler = BackgroundScheduler(timezone="America/Caracas")
    
    # 1. IMMEDIATE CHECK: Sync at startup if not already synced today
    # This addresses the issue of misses if the server was off at 23:30
    def startup_sync_check():
        logger.info("Scheduler: Performing startup BCV sync check...")
        scheduled_bcv_sync()
        
    scheduler.add_job(
        startup_sync_check,
        trigger='date', # Runs once now
        id="startup_bcv_sync",
        name="Sync BCV at startup"
    )

    # 2. Daily scheduled sync for 11:30 PM (VET)
    trigger = CronTrigger(hour=23, minute=30, timezone="America/Caracas")
    
    scheduler.add_job(
        scheduled_bcv_sync,
        trigger=trigger,
        id="bcv_sync_job",
        name="Sync BCV rate at end of night (23:30 VET)",
        replace_existing=True
    )
    
    scheduler.start()
    logger.info("Background scheduler started. BCV sync scheduled for 23:30 (VET) daily.")
    return scheduler

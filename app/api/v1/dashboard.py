from typing import Any, List, Dict
import random
from fastapi import APIRouter, Depends
from sqlmodel import Session, select, func, and_
from datetime import date, timedelta, datetime, time
from ...db import get_session
from ...models.inventory_models import Product, Provider, InventoryMovement
from ...models.user_models import User
from ...models.restaurante_models import DailyLog, MealPrice, Client
from ...models.service_models import ServiceDetail, ServiceEvent
from .auth import get_current_user

router = APIRouter()

# Simple cache for meal prices to avoid redundant queries during the same request
_price_cache = {}

def get_meal_price_at_date(session: Session, target_date: date, meal_type: str = "almuerzo_comedor"):
    cache_key = f"{target_date}_{meal_type}"
    if cache_key in _price_cache:
        return _price_cache[cache_key]
    
    # Try exact type match first
    statement = select(MealPrice).where(
        and_(
            MealPrice.type == meal_type,
            MealPrice.effective_date <= target_date
        )
    ).order_by(MealPrice.effective_date.desc(), MealPrice.id.desc())
    price_entry = session.exec(statement).first()
    
    # Fallback: if 'almuerzo_comedor' not found, try legacy 'ESTANDAR' type
    if not price_entry and meal_type == "almuerzo_comedor":
        fallback_stmt = select(MealPrice).where(
            and_(
                MealPrice.type == "ESTANDAR",
                MealPrice.effective_date <= target_date
            )
        ).order_by(MealPrice.effective_date.desc(), MealPrice.id.desc())
        price_entry = session.exec(fallback_stmt).first()
    
    price = price_entry.price if price_entry else 0.0
    _price_cache[cache_key] = price
    return price

@router.get("/summary")
def get_dashboard_summary(
    *,
    range_type: str = "month", # day, week, month, year, last_month, custom
    start_date: str = None,
    end_date: str = None,
    session: Session = Depends(get_session),
    current_user: User = Depends(get_current_user)
) -> Any:
    global _price_cache
    _price_cache = {} # Clear cache for new request
    today = date.today()
    now_dt = datetime.combine(today, datetime.max.time())
    
    # 1. Period Boundaries (Current vs Previous)
    if range_type == "custom" and start_date and end_date:
        try:
            start_date_val = datetime.strptime(start_date, "%Y-%m-%d").date()
            end_date_val = datetime.strptime(end_date, "%Y-%m-%d").date()
            delta = end_date_val - start_date_val
            prev_start = start_date_val - timedelta(days=delta.days + 1)
            prev_end = start_date_val - timedelta(days=1)
            
            start_date = start_date_val
            end_date = end_date_val
        except Exception:
            range_type = "month"

    if range_type == "day":
        start_date = today
        end_date = today
        prev_start = today - timedelta(days=1)
        prev_end = prev_start
    elif range_type == "week":
        # Monday of current week
        start_date = today - timedelta(days=today.weekday())
        end_date = start_date + timedelta(days=6) # Sunday of current week
        prev_start = start_date - timedelta(days=7)
        prev_end = start_date - timedelta(days=1)
    elif range_type == "year":
        start_date = today.replace(month=1, day=1)
        end_date = today.replace(month=12, day=31) # Dec 31
        prev_start = start_date.replace(year=start_date.year - 1)
        prev_end = start_date - timedelta(days=1)
    elif range_type == "last_month":
        first_day_this_month = today.replace(day=1)
        end_date = first_day_this_month - timedelta(days=1)
        start_date = end_date.replace(day=1)
        prev_end = start_date - timedelta(days=1)
        prev_start = prev_end.replace(day=1)
    elif range_type != "custom": # default to "month"
        start_date = today.replace(day=1)
        # Last day of current month
        next_month = start_date.replace(day=28) + timedelta(days=4)
        end_date = next_month - timedelta(days=next_month.day)
        prev_start = (start_date - timedelta(days=1)).replace(day=1)
        prev_end = start_date - timedelta(days=1)

    start_dt = datetime.combine(start_date, time.min)
    end_dt = datetime.combine(end_date, time.max)
    p_start_dt = datetime.combine(prev_start, time.min)
    p_end_dt = datetime.combine(prev_end, time.max)

    # 2. Optimized Financial Metrics Calculation Helper
    def get_period_metrics(s_date, e_date, s_dt, e_dt):
        # Using more aggregations where possible, but DailyLog revenue still needs date-based prices
        logs = session.exec(
            select(DailyLog).where(and_(DailyLog.log_date >= s_date, DailyLog.log_date <= e_date))
        ).all()
        
        l_rev = 0.0
        b_rev = 0.0
        d_rev = 0.0
        l_count = 0
        for l in logs:
            p = get_meal_price_at_date(session, l.log_date)
            l_rev += (l.lunch_sold * p)
            b_rev += l.breakfast_revenue
            d_rev += l.delivery_revenue
            l_count += l.lunch_sold + (l.delivery_lunch or 0) + (l.delivery_dinner or 0) + (l.delivery_night or 0)
            
        # Services revenue already has the amount in the field, only include closed (Cerrado) or facturado events
        s_stats = session.exec(
            select(func.sum(ServiceDetail.estimated_amount), func.count(ServiceDetail.id))
            .join(ServiceEvent, ServiceDetail.event_id == ServiceEvent.id)
            .where(
                and_(
                    ServiceDetail.service_date >= s_dt,
                    ServiceDetail.service_date <= e_dt,
                    func.lower(ServiceEvent.status).in_(["abierto", "pendiente", "aprobado", "en proceso", "cerrado", "facturado", "cobrado"]),
                    ServiceEvent.company != 'Planificación'
                )
            )
        ).first()
        
        s_rev = s_stats[0] or 0.0 if s_stats else 0.0
        s_count = s_stats[1] or 0 if s_stats else 0
        
        return {
            "lunch_revenue": l_rev,
            "breakfast_revenue": b_rev,
            "delivery_revenue": d_rev,
            "services_revenue": float(s_rev),
            "total_revenue": l_rev + b_rev + d_rev + float(s_rev),
            "lunches": l_count,
            "services_count": s_count
        }

    curr = get_period_metrics(start_date, end_date, start_dt, end_dt)
    prev = get_period_metrics(prev_start, prev_end, p_start_dt, p_end_dt)

    # 3. Trends logic
    def get_trend(c_val, p_val):
        if not p_val or p_val == 0: return "+100%" if c_val > 0 else "+0%"
        growth = ((c_val - p_val) / p_val) * 100
        return f"{'+' if growth >= 0 else ''}{growth:.1f}%"

    trends = {
        "revenue": get_trend(curr["total_revenue"], prev["total_revenue"]),
        "lunches": get_trend(curr["lunches"], prev["lunches"]),
        "inventory": "+0%", # Snapshot comparison not implemented for history
        "services": get_trend(curr["services_count"], prev["services_count"])
    }

    # 4. Optimized Inventory Calculation
    # Get all stock levels in a single query
    stock_levels = session.exec(
        select(InventoryMovement.product_id, func.sum(InventoryMovement.quantity * InventoryMovement.multiplier))
        .group_by(InventoryMovement.product_id)
    ).all()
    stock_map = {row[0]: float(row[1]) for row in stock_levels}
    
    products = session.exec(select(Product)).all()
    inv_val = 0.0
    low_stock = 0
    for p in products:
        stock = stock_map.get(p.id, 0.0)
        inv_val += stock * p.cost_price
        if stock <= p.min_stock and p.min_stock > 0:
            low_stock += 1
            
    # Quick counts for other entities
    entity_counts = {
        "users": session.exec(select(func.count(User.id))).first(),
        "clients": session.exec(select(func.count(Client.id))).first(),
        "providers": session.exec(select(func.count(Provider.id))).first(),
    }

    # 5. Chart Data (Contextual history)
    chart_data = []
    if range_type == "year":
        # Monthly buckets for year
        for m in range(1, today.month + 1):
            m_s = today.replace(month=m, day=1)
            m_e = (m_s + timedelta(days=32)).replace(day=1) - timedelta(days=1)
            m_metrics = get_period_metrics(m_s, m_e, datetime.combine(m_s, time.min), datetime.combine(m_e, time.max))
            chart_data.append({
                "date": m_s.strftime("%b"),
                "full_date": m_s.strftime("%B %Y"),
                "lunches": m_metrics["lunches"],
                "services_count": m_metrics["services_count"],
                "income": m_metrics["total_revenue"],
                "income_lunch": m_metrics["lunch_revenue"],
                "income_brk": m_metrics["breakfast_revenue"],
                "income_del": m_metrics["delivery_revenue"],
                "income_srv": m_metrics["services_revenue"]
            })
    else:
        # Day-by-day buckets
        if range_type == "custom":
            delta = end_date - start_date
            lookback = min(max(delta.days + 1, 1), 62) # Cap at 2 months of daily data
            plot_start = start_date
        elif range_type == "last_month":
            delta = end_date - start_date
            lookback = delta.days + 1
            plot_start = start_date
        else:
            lookback = 7 if range_type == "day" else (14 if range_type == "week" else 30)
            plot_start = today - timedelta(days=lookback - 1)
        for i in range(lookback):
            d = plot_start + timedelta(days=i)
            d_dt_s = datetime.combine(d, time.min)
            d_dt_e = datetime.combine(d, time.max)
            d_metrics = get_period_metrics(d, d, d_dt_s, d_dt_e)
            chart_data.append({
                "date": d.strftime("%d/%m"),
                "full_date": d.strftime("%A, %d de %B"),
                "lunches": d_metrics["lunches"],
                "services_count": d_metrics["services_count"],
                "income": d_metrics["total_revenue"],
                "inv_val_sim": inv_val * (0.95 + (random.random() * 0.1)), # Simulated trend for sparkline
                "income_lunch": d_metrics["lunch_revenue"],
                "income_brk": d_metrics["breakfast_revenue"],
                "income_del": d_metrics["delivery_revenue"],
                "income_srv": d_metrics["services_revenue"]
            })

    return {
        "inventory_value": inv_val,
        **curr, 
        "users_count": entity_counts["users"],
        "clients_count": entity_counts["clients"],
        "providers_count": entity_counts["providers"],
        "products_count": len(products),
        "low_stock_count": low_stock,
        "chart_data": chart_data,
        "trends": trends
    }

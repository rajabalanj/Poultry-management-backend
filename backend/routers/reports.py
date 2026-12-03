# Standard library imports
import os
import json
from collections import defaultdict
from datetime import datetime, date
from itertools import groupby
from typing import List, Optional

# Third-party imports
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import and_, cast, func
from sqlalchemy.orm import Session

# Local application imports
from database import get_db
from models.batch import Batch
from models.bovanswhitelayerperformance import BovansWhiteLayerPerformance
from models.bv300_layer_performance import BV300LayerPerformance
from models.bv300_rearing_performance import BV300RearingPerformance
from models.highline_performance import HighlinePerformance
from models.app_config import AppConfig
from models.daily_batch import DailyBatch
from models.inventory_items import InventoryItem
from models.sales_order_items import SalesOrderItem
from models.sales_orders import SalesOrder, SalesOrderStatus
from schemas.reports import TopSellingItem, CompositionUsageReport
from utils.tenancy import get_tenant_id
from crud.daily_batch import get_monthly_egg_production as get_monthly_egg_production_crud
from crud.composition_usage_history import get_composition_usage_by_date_range
from decimal import Decimal

class DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super(DecimalEncoder, self).default(obj)


def _is_layer_age(age_str):
    """Return True if age_str represents >= 18 (weeks). Age may be stored as string like '18.3'."""
    try:
        return float(age_str) > 17
    except (ValueError, TypeError):
        return False


def _weighted_hd_metrics(rows):
    layer_rows = [row for row in rows if _is_layer_age(row.age)]
    hen_days = sum(max(float(row.closing_count or 0), 0) for row in layer_rows)
    eggs = sum(
        float(row.total_eggs or 0)
        for row in layer_rows
        if float(row.closing_count or 0) > 0
    )
    standard_rows = [
        (float(row.standard_hen_day_percentage), float(row.closing_count or 0))
        for row in layer_rows
        if row.standard_hen_day_percentage is not None and float(row.closing_count or 0) > 0
    ]
    standard_hen_days = sum(weight for _, weight in standard_rows)
    weighted_standard = sum(value * weight for value, weight in standard_rows)

    return (
        eggs / hen_days if hen_days else 0,
        weighted_standard / standard_hen_days if standard_hen_days else 0,
    )


def _get_standard_source(db: Session, tenant_id: str, batch_id: Optional[int] = None):
    if not tenant_id:
        return "bovans"

    if batch_id is not None:
        batch_source = db.query(Batch.performance_standard_source).filter(
            Batch.id == batch_id,
            Batch.tenant_id == tenant_id
        ).scalar()
        if batch_source and str(batch_source).strip():
            normalized = str(batch_source).strip().lower().replace('-', '').replace('_', '')
            if normalized in ["bovans", "bv300", "highline"]:
                return normalized

    config = db.query(AppConfig).filter(
        AppConfig.tenant_id == tenant_id,
        AppConfig.name == "performance_standard_source"
    ).first()
    if config and config.value and str(config.value).strip():
        normalized = str(config.value).strip().lower().replace('-', '').replace('_', '')
        if normalized in ["bovans", "bv300", "highline"]:
            return normalized
    return "bovans"


def _get_standard_lookup_week(source: str, week: int):
    if source == "bv300":
        if week <= 18:
            return min(max(week, 1), 18)
        return min(max(week, 19), 80)

    # Bovans behavior
    return min(max(week, 1), 100)


def _get_standard_performance(db: Session, tenant_id: str, age_weeks: int, batch_id: Optional[int] = None):
    source = _get_standard_source(db, tenant_id, batch_id)
    if age_weeks is None:
        return None

    if source == "bv300":
        if age_weeks <= 18:
            model = BV300RearingPerformance
            age_weeks = min(max(age_weeks, 1), 18)
        else:
            model = BV300LayerPerformance
            age_weeks = min(max(age_weeks, 19), 80)
    elif source == "highline":
        model = HighlinePerformance
        age_weeks = min(max(age_weeks, 1), 100)
    else:
        model = BovansWhiteLayerPerformance
        age_weeks = min(max(age_weeks, 1), 100)

    query = db.query(model).filter(model.age_weeks == age_weeks)
    if hasattr(model, "tenant_id"):
        # Match tenant-specific standard first, otherwise fall back to global (tenant_id is NULL) or any row
        standard = query.filter(model.tenant_id == tenant_id).first()
        if not standard:
            standard = query.filter(model.tenant_id.is_(None)).first()
        return standard
    return query.first()


def get_daily_batches_by_date_range(db: Session, start_date: date, end_date: date, tenant_id: str):
    return db.query(DailyBatch).filter(
        and_(DailyBatch.batch_date >= start_date,
             DailyBatch.batch_date <= end_date,
             DailyBatch.tenant_id == tenant_id)
    ).all()

router = APIRouter(
    prefix="/reports",
    tags=["reports"],
)

@router.get("/monthly-egg-production", tags=["Egg Reports"])
def get_monthly_egg_production(
    start_date: date,
    end_date: date,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Get a monthly report of egg production.
    """
    return get_monthly_egg_production_crud(db=db, start_date=start_date, end_date=end_date, tenant_id=tenant_id)

@router.get("/composition-usage-report", response_model=CompositionUsageReport, tags=["Composition Reports"])
def get_composition_usage_report(
    start_date: date,
    end_date: date,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Get a report of composition usage within a date range.
    """
    report_data = get_composition_usage_by_date_range(db=db, start_date=start_date, end_date=end_date, tenant_id=tenant_id)
    return {"report": report_data}


@router.get("/top-selling-items", response_model=List[TopSellingItem], tags=["Sales Reports"])
def get_top_selling_items_report(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    limit: int = 10,
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id)
):
    """
    Generate a report of top-selling inventory items based on sales orders.
    """
    query = (
        db.query(
            InventoryItem.id.label("item_id"),
            InventoryItem.name,
            func.sum(SalesOrderItem.quantity).label("total_quantity_sold")
        )
        .join(SalesOrderItem, InventoryItem.id == SalesOrderItem.inventory_item_id)
        .join(SalesOrder, SalesOrderItem.sales_order_id == SalesOrder.id)
        .filter(SalesOrder.tenant_id == tenant_id)
        .filter(SalesOrder.status.in_([SalesOrderStatus.APPROVED, SalesOrderStatus.PAID]))
    )

    if start_date:
        query = query.filter(SalesOrder.order_date >= start_date)
    if end_date:
        query = query.filter(SalesOrder.order_date <= end_date)

    top_items = (
        query.group_by(InventoryItem.id, InventoryItem.name)
        .order_by(func.sum(SalesOrderItem.quantity).desc())
        .limit(limit)
        .all()
    )
    
    return top_items

def _calculate_cumulative_report(db: Session, batch_id: int, current_week: int, hen_housing: int, current_summary: dict, tenant_id: str):
    """Calculate cumulative report data"""
    
    # Calculate cumulative feed from week 18 to current week
    cum_feed_total = 0
    cum_egg_total = 0
    for w in range(18, current_week + 1):
        week_start_age = (w - 1) + 0.1
        week_end_age = (w - 1) + 0.7
        week_batches = db.query(DailyBatch).filter(
            DailyBatch.batch_id == batch_id,
            DailyBatch.age >= week_start_age,
            DailyBatch.age <= week_end_age,
            DailyBatch.tenant_id == tenant_id
        ).all()
        
        week_feed = sum(batch.feed_in_kg for batch in week_batches if batch.feed_in_kg is not None)
        cum_feed_total += week_feed
        
        week_eggs = sum(batch.total_eggs for batch in week_batches if batch.total_eggs is not None)
        cum_egg_total += week_eggs
    
    # Get standard data using the batch selection or tenant-wide fallback.
    source = _get_standard_source(db, tenant_id, batch_id)
    lookup_week = current_week
    if source == "bovans":
        lookup_week = 100 if current_week > 100 else current_week
    else:
        lookup_week = _get_standard_lookup_week(source, current_week)

    standard_data = _get_standard_performance(db, tenant_id, lookup_week, batch_id)
    
    # Section 1: Feed data
    standard_cum_feed = 0.0
    if standard_data:
        if hasattr(standard_data, "feed_intake_cum_kg") and standard_data.feed_intake_cum_kg is not None:
            standard_cum_feed = float(standard_data.feed_intake_cum_kg)
        elif hasattr(standard_data, "cumulative_feed_kg") and standard_data.cumulative_feed_kg is not None:
            standard_cum_feed = float(standard_data.cumulative_feed_kg)
        elif hasattr(standard_data, "feed_intake_cum_g") and standard_data.feed_intake_cum_g is not None:
            standard_cum_feed = float(standard_data.feed_intake_cum_g) / 1000

    standard_eggs_cum = 0.0
    if standard_data:
        if hasattr(standard_data, "eggs_per_bird_cum") and standard_data.eggs_per_bird_cum is not None:
            standard_eggs_cum = float(standard_data.eggs_per_bird_cum)
        elif hasattr(standard_data, "cumulative_eggs") and standard_data.cumulative_eggs is not None:
            standard_eggs_cum = float(standard_data.cumulative_eggs)

    standard_weekly_feed = 0.0
    if standard_data:
        if hasattr(standard_data, "feed_intake_per_day_g") and standard_data.feed_intake_per_day_g is not None:
            standard_weekly_feed = round((float(standard_data.feed_intake_per_day_g) * 7 / 1000), 4)
        elif hasattr(standard_data, "daily_feed_intake_g") and standard_data.daily_feed_intake_g is not None:
            standard_weekly_feed = round((float(standard_data.daily_feed_intake_g) * 7 / 1000), 4)

    standard_livability = 0.0
    if standard_data:
        if hasattr(standard_data, "livability_percent") and standard_data.livability_percent is not None:
            standard_livability = float(standard_data.livability_percent)
        elif hasattr(standard_data, "livability") and standard_data.livability is not None:
            standard_livability = float(standard_data.livability)

    standard_feed_per_day = 0.0
    if standard_data:
        if hasattr(standard_data, "feed_intake_per_day_g") and standard_data.feed_intake_per_day_g is not None:
            standard_feed_per_day = float(standard_data.feed_intake_per_day_g)
        elif hasattr(standard_data, "daily_feed_intake_g") and standard_data.daily_feed_intake_g is not None:
            standard_feed_per_day = float(standard_data.daily_feed_intake_g)

    standard_weekly_egg = 5.0
    if standard_data:
        if hasattr(standard_data, "eggs_per_bird_weekly") and standard_data.eggs_per_bird_weekly is not None:
            standard_weekly_egg = float(standard_data.eggs_per_bird_weekly)
        elif hasattr(standard_data, "lay_percent") and standard_data.lay_percent is not None:
            standard_weekly_egg = round(7.0 * float(standard_data.lay_percent) / 100.0, 2)

    section1 = {
        "cum_feed": {
            "cum": float(cum_feed_total),
            "actual": round(float(cum_feed_total) / hen_housing, 4) if hen_housing > 0 else 0.0,
            "standard": standard_cum_feed,
            "diff": 0  # Will calculate after
        },
        "weekly_feed": {
            "cum": float(current_summary["actual_feed_consumed"]),
            "actual": round(float(current_summary["actual_feed_consumed"]) / hen_housing, 4) if hen_housing > 0 else 0.0,
            "standard": standard_weekly_feed,
            "diff": 0  # Will calculate after
        },
        "cum_egg": {
            "cum": float(cum_egg_total),
            "actual": round(float(cum_egg_total) / hen_housing, 4) if hen_housing > 0 else 0.0,
            "standard": standard_eggs_cum,
            "diff": 0  # Will calculate after
        },
        "weekly_egg": {
            "cum": float(current_summary["total_eggs"]),
            "actual": round(float(current_summary["total_eggs"]) / current_summary["opening_count"], 4) if current_summary["opening_count"] > 0 else 0.0,
            "standard": standard_weekly_egg,
            "diff": 0  # Will calculate after
        }
    }
    
    # Calculate diff for section 1
    section1["cum_feed"]["diff"] = round(section1["cum_feed"]["actual"] - section1["cum_feed"]["standard"], 4)
    section1["weekly_feed"]["diff"] = round(section1["weekly_feed"]["actual"] - section1["weekly_feed"]["standard"], 4)
    section1["cum_egg"]["diff"] = round(section1["cum_egg"]["actual"] - section1["cum_egg"]["standard"], 4)
    section1["weekly_egg"]["diff"] = round(section1["weekly_egg"]["actual"] - section1["weekly_egg"]["standard"], 4)
    
    # Section 2: Performance data
    section2 = {
        "livability": {
            "actual": round((current_summary["closing_count"] / hen_housing) * 100, 2) if hen_housing > 0 else 0,
            "standard": standard_livability,
            "diff": 0  # Will calculate after
        },
        "feed_grams": {
            "actual": round((current_summary["actual_feed_consumed"] * 1000) / (hen_housing * 7), 2) if hen_housing > 0 else 0,
            "standard": standard_feed_per_day,
            "diff": 0  # Will calculate after
        }
    }
    
    # Calculate diff for section 2
    section2["livability"]["diff"] = round(section2["livability"]["actual"] - section2["livability"]["standard"], 2)
    section2["feed_grams"]["diff"] = round(section2["feed_grams"]["actual"] - section2["feed_grams"]["standard"], 2)
    
    return {
        "section1": section1,
        "section2": section2
    }

def _calculate_summary(batches: list[DailyBatch], query_start_date: date, query_end_date: date, is_single_batch: bool):
    """Helper function to calculate summary statistics for a list of daily batches."""
    if not batches:
        return None

    summary_opening_count = 0
    summary_closing_count = 0
    summary_birds_added = 0

    # Import is now at the top of the file

    # The caller must sort batches by batch_id, then date.
    grouped_batches = groupby(batches, key=lambda b: b.batch_id)

    if is_single_batch:
        # For a single batch, take the opening count of the first day and closing count of the last day.
        # The 'batches' list is already sorted by date.
        summary_opening_count = batches[0].opening_count
        summary_closing_count = batches[-1].closing_count
        summary_birds_added = sum(b.birds_added for b in batches if b.birds_added is not None)
    else:
        # For multiple batches (consolidation), sum the opening count of the first day and closing count of the last day for each batch.
        for _, group in grouped_batches:
            batch_records = list(group)
            if batch_records:
                summary_opening_count += batch_records[0].opening_count
                summary_closing_count += batch_records[-1].closing_count
                summary_birds_added += sum(b.birds_added for b in batch_records if b.birds_added is not None)

    # Calculate highest age across all batches and all dates in the provided list
    highest_age = 0.0
    for b in batches:
        try:
            age_val = float(b.age) if b.age is not None else 0.0
            if age_val > highest_age:
                highest_age = age_val
        except (ValueError, TypeError):
            continue # Ignore invalid age values

    # Sum totals
    total_mortality = sum(b.mortality for b in batches)
    total_culls = sum(b.culls for b in batches)
    total_table_eggs = sum(b.table_eggs for b in batches)
    total_jumbo = sum(b.jumbo for b in batches if b.jumbo is not None)
    total_cr = sum(b.cr for b in batches)
    total_eggs = total_table_eggs + total_jumbo + total_cr

    # Filter for layer batches (age >= 18 weeks) for HD calculations
    layer_batches = [b for b in batches if _is_layer_age(b.age)]
    avg_hd, avg_standard_hd = _weighted_hd_metrics(layer_batches)

    return {
        "opening_count": summary_opening_count,
        "mortality": total_mortality,
        "culls": total_culls,
        "closing_count": summary_closing_count,
        "table_eggs": total_table_eggs,
        "jumbo": total_jumbo,
        "cr": total_cr,
        "total_eggs": total_eggs,
        "hd": round(avg_hd, 4),
        "standard_hen_day_percentage": round(avg_standard_hd, 4),
        "highest_age": round(highest_age, 1),
        "birds_added": summary_birds_added
    }


@router.get("/weekly-layer-report")
def get_weekly_layer_report(
    batch_id: int,
    week: int,  # e.g., 18 for week 18.1-18.7
    db: Session = Depends(get_db),
    tenant_id: str = Depends(get_tenant_id)
):
    """Get weekly report for layer birds based on age range (e.g., week 18 = 18.1 to 18.7)"""
    if week < 1:
        raise HTTPException(status_code=400, detail="Week must be 1 or greater.")
    
    # The 'week' parameter refers to the week of life (e.g., week 1 is age 0.1-0.7).
    # So, for the Nth week, the age starts at (N-1).
    start_age_week = week - 1
    start_age = start_age_week + 0.1
    end_age = start_age_week + 0.7
    
    # Get daily batches for the specified age range
    daily_batches = db.query(DailyBatch).filter(
        DailyBatch.batch_id == batch_id,
        DailyBatch.age >= start_age,
        DailyBatch.age <= end_age,
        DailyBatch.tenant_id == tenant_id
    ).order_by(DailyBatch.batch_date.asc()).all()
    
    if not daily_batches:
        raise HTTPException(status_code=404, detail=f"No data found for batch {batch_id} at week {week}")
    
    # Get hen housing (closing count at age 17.7)
    hen_housing_record = db.query(DailyBatch).filter(
        DailyBatch.batch_id == batch_id,
        DailyBatch.age == 16.7,
        DailyBatch.tenant_id == tenant_id
    ).first()
    
    hen_housing = hen_housing_record.closing_count if hen_housing_record else 0
    
    # Calculate summary using existing logic
    start_date = daily_batches[0].batch_date
    end_date = daily_batches[-1].batch_date
    summary_data = _calculate_summary(daily_batches, start_date, end_date, is_single_batch=True)
    
    if summary_data:
        total_actual_feed_consumed = sum(record.feed_in_kg for record in daily_batches if record.feed_in_kg is not None)
        total_standard_feed_consumption = sum(record.standard_feed_in_kg * record.opening_count for record in daily_batches if record.standard_feed_in_kg is not None and record.opening_count is not None)
        
        summary_data["actual_feed_consumed"] = total_actual_feed_consumed
        summary_data["standard_feed_consumption"] = total_standard_feed_consumption
        summary_data["hen_housing"] = hen_housing
        
        # Calculate hen housing percentages
        if hen_housing > 0:
            summary_data["opening_percent"] = round((summary_data["opening_count"] * 100) / hen_housing, 2)
            summary_data["mort_percent"] = round((summary_data["mortality"] * 100) / hen_housing, 2)
            summary_data["culls_percent"] = round((summary_data["culls"] * 100) / hen_housing, 2)
            summary_data["closing_percent"] = round((summary_data["closing_count"] * 100) / hen_housing, 2)
            summary_data["feed_per_bird_per_day_grams"] = round((total_actual_feed_consumed * 1000) / (hen_housing * 7), 2)
        else:
            summary_data["opening_percent"] = 0
            summary_data["mort_percent"] = 0
            summary_data["culls_percent"] = 0
            summary_data["closing_percent"] = 0
            summary_data["feed_per_bird_per_day_grams"] = 0
    
    # Prepare detailed results
    detailed_result = []
    for batch in daily_batches:
        actual_feed_consumed = batch.feed_in_kg
        standard_feed_consumption = None
        if batch.standard_feed_in_kg is not None and batch.opening_count is not None:
            standard_feed_consumption = batch.standard_feed_in_kg * batch.opening_count

        detailed_result.append({
            "batch_id": batch.batch_id,
            "batch_no": batch.batch_no,
            "batch_date": batch.batch_date.strftime("%d-%m-%Y"),
            "shed_id": batch.shed_id,
            "age": batch.age,
            "opening_count": batch.opening_count,
            "mortality": batch.mortality,
            "culls": batch.culls,
            "closing_count": batch.closing_count,
            "table_eggs": batch.table_eggs,
            "jumbo": batch.jumbo,
            "cr": batch.cr,
            "total_eggs": batch.total_eggs,
            "batch_type": batch.batch_type,
            "hd": batch.hd,
            "standard_hen_day_percentage": batch.standard_hen_day_percentage if batch.standard_hen_day_percentage is not None else None,
            "performance_standard_source": _get_standard_source(db, tenant_id, batch_id),
            "actual_feed_consumed": actual_feed_consumed,
            "standard_feed_consumption": standard_feed_consumption,
            "is_active": batch.batch.is_active,
            "birds_added": batch.birds_added,
        })
    
    # Calculate cumulative report
    cumulative_report = _calculate_cumulative_report(db, batch_id, week, hen_housing, summary_data, tenant_id)
    
    # Use custom JSON encoder to handle Decimal objects
    response_content = {
        "details": detailed_result,
        "summary": summary_data,
        "week": week,
        "age_range": f"{start_age} - {end_age}",
        "hen_housing": hen_housing,
        "cumulative_report": cumulative_report
    }
    return JSONResponse(content=json.loads(json.dumps(response_content, cls=DecimalEncoder)))

@router.get("/snapshot")
def get_snapshot(start_date: str, end_date: str, batch_id: Optional[int] = None, db: Session = Depends(get_db), tenant_id: str = Depends(get_tenant_id)):
    """
    Get a snapshot of batches between the specified start_date and end_date.
    If batch_id is provided, returns all rows for that batch.
    If batch_id is not provided, consolidates data into one row per batch.
    """
    try:
        start_date_obj = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_date_obj = datetime.strptime(end_date, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid date format. Please use YYYY-MM-DD for both start_date and end_date")

    if start_date_obj > end_date_obj:
        raise HTTPException(status_code=400, detail="Start date cannot be after the end date")

    query = db.query(DailyBatch).join(Batch).filter(
        DailyBatch.batch_date >= start_date_obj,
        DailyBatch.batch_date <= end_date_obj,
        Batch.tenant_id == tenant_id
    )

    summary_data = None
    detailed_result = []

    if batch_id is not None:
        batch_obj = db.query(Batch).filter(Batch.id == batch_id, Batch.tenant_id == tenant_id).first()
        if not batch_obj:
            raise HTTPException(status_code=404, detail="Batch not found")

        query = query.filter(DailyBatch.batch_id == batch_id)
        daily_batches = query.order_by(DailyBatch.batch_date.asc()).all()
        summary_data = _calculate_summary(daily_batches, start_date_obj, end_date_obj, is_single_batch=True)

        if summary_data:
            total_actual_feed_consumed = sum(record.feed_in_kg for record in daily_batches if record.feed_in_kg is not None)
            total_standard_feed_consumption = sum(record.standard_feed_in_kg * record.opening_count for record in daily_batches if record.standard_feed_in_kg is not None and record.opening_count is not None)
            
            summary_data["actual_feed_consumed"] = total_actual_feed_consumed
            summary_data["standard_feed_consumption"] = total_standard_feed_consumption

        # For a single batch, the details are the daily records
        for batch in daily_batches:
            actual_feed_consumed = batch.feed_in_kg
            standard_feed_consumption = None
            if batch.standard_feed_in_kg is not None and batch.opening_count is not None:
                standard_feed_consumption = batch.standard_feed_in_kg * batch.opening_count

            detailed_result.append({
                "batch_id": batch.batch_id,
                "batch_no": batch.batch_no,
                "batch_date": batch.batch_date.strftime("%d-%m-%Y"),
                "shed_id": batch.shed_id,
                "age": batch.age,
                "opening_count": batch.opening_count,
                "mortality": batch.mortality,
                "culls": batch.culls,
                "closing_count": batch.closing_count,
                "table_eggs": batch.table_eggs,
                "jumbo": batch.jumbo,
                "cr": batch.cr,
                "total_eggs": batch.total_eggs,
                "batch_type": batch.batch_type,
                "hd": batch.hd,
                "standard_hen_day_percentage": batch.standard_hen_day_percentage if batch.standard_hen_day_percentage is not None else None,
                "performance_standard_source": _get_standard_source(db, tenant_id, batch_id),
                "actual_feed_consumed": actual_feed_consumed,
                "standard_feed_consumption": standard_feed_consumption,
                "is_active": batch_obj.is_active,
                "birds_added": batch.birds_added,
            })

    else:
        # No batch_id provided, so we consolidate.
        
        # Subquery to get the first opening count for each batch in the date range
        first_opening_sq = (
            db.query(
                DailyBatch.batch_id,
                DailyBatch.opening_count.label("first_opening_count")
            )
            .filter(
                DailyBatch.batch_date >= start_date_obj,
                DailyBatch.batch_date <= end_date_obj,
                DailyBatch.tenant_id == tenant_id
            )
            .order_by(DailyBatch.batch_id, DailyBatch.batch_date.asc())
            .distinct(DailyBatch.batch_id)
            .subquery('first_opening_sq')
        )

        # Subquery to get the last closing count for each batch in the date range
        last_closing_sq = (
            db.query(
                DailyBatch.batch_id,
                DailyBatch.closing_count.label("last_closing_count")
            )
            .filter(
                DailyBatch.batch_date >= start_date_obj,
                DailyBatch.batch_date <= end_date_obj,
                DailyBatch.tenant_id == tenant_id
            )
            .order_by(DailyBatch.batch_id, DailyBatch.batch_date.desc())
            .distinct(DailyBatch.batch_id)
            .subquery('last_closing_sq')
        )
        
        # Subquery to get the last batch type for each batch in the date range
        last_batch_type_sq = (
            db.query(
                DailyBatch.batch_id,
                DailyBatch.batch_type.label("last_batch_type")
            )
            .filter(
                DailyBatch.batch_date >= start_date_obj,
                DailyBatch.batch_date <= end_date_obj,
                DailyBatch.tenant_id == tenant_id
            )
            .order_by(DailyBatch.batch_id, DailyBatch.batch_date.desc())
            .distinct(DailyBatch.batch_id)
            .subquery('last_batch_type_sq')
        )

        # Fetch all daily rows for the tenant & date range and aggregate in Python
        # Import is now at the top of the file

        daily_rows = (
            db.query(DailyBatch)
            .select_from(DailyBatch)
            .join(Batch, DailyBatch.batch_id == Batch.id)
            .filter(
                DailyBatch.batch_date >= start_date_obj,
                DailyBatch.batch_date <= end_date_obj,
                Batch.tenant_id == tenant_id,
            )
            .order_by(DailyBatch.batch_id, DailyBatch.batch_date)
            .all()
        )

        groups = defaultdict(list)
        for row in daily_rows:
            groups[row.batch_id].append(row)

        detailed_result = []
        for batch_id, rows in groups.items():
            # first and last records per batch in the date range (rows are ordered by date)
            first = rows[0]
            last = rows[-1]

            total_mortality = sum(r.mortality or 0 for r in rows)
            total_culls = sum(r.culls or 0 for r in rows)
            total_table_eggs = sum(r.table_eggs or 0 for r in rows)
            total_jumbo = sum(r.jumbo or 0 for r in rows)
            total_cr = sum(r.cr or 0 for r in rows)
            total_eggs = total_table_eggs + total_jumbo + total_cr

            avg_hd, avg_std_hd = _weighted_hd_metrics(rows)

            highest_age = 0.0
            for r in rows:
                try:
                    a = float(r.age) if r.age is not None else 0.0
                    if a > highest_age:
                        highest_age = a
                except (ValueError, TypeError):
                    continue

            total_birds_added = sum(r.birds_added or 0 for r in rows)

            actual_feed_consumed = sum(r.feed_in_kg for r in rows if r.feed_in_kg is not None)
            standard_feed_consumption = sum(r.standard_feed_in_kg * r.opening_count for r in rows if r.standard_feed_in_kg is not None and r.opening_count is not None)
            
            detailed_result.append({
                "batch_id": batch_id,
                "batch_no": first.batch_no,
                "shed_id": first.shed_id,
                "opening_count": first.opening_count,
                "mortality": total_mortality,
                "culls": total_culls,
                "closing_count": last.closing_count,
                "table_eggs": total_table_eggs,
                "jumbo": total_jumbo,
                "cr": total_cr,
                "total_eggs": total_eggs,
                "hd": round(avg_hd, 4),
                "standard_hen_day_percentage": round(avg_std_hd, 4),
                "actual_feed_consumed": actual_feed_consumed,
                "standard_feed_consumption": standard_feed_consumption,
                "highest_age": round(highest_age, 1),
                "batch_type": last.batch_type,
                "is_active": first.batch.is_active,
                "birds_added": total_birds_added,
                "performance_standard_source": _get_standard_source(db, tenant_id, batch_id),
            })
        # import pdb; pdb.set_trace()

        if detailed_result:
            avg_hd, avg_std_hd = _weighted_hd_metrics(daily_rows)

            summary_data = {
                "opening_count": sum(r['opening_count'] for r in detailed_result),
                "mortality": sum(r['mortality'] for r in detailed_result),
                "culls": sum(r['culls'] for r in detailed_result),
                "closing_count": sum(r['closing_count'] for r in detailed_result),
                "table_eggs": sum(r['table_eggs'] for r in detailed_result),
                "jumbo": sum(r['jumbo'] for r in detailed_result),
                "cr": sum(r['cr'] for r in detailed_result),
                "total_eggs": sum(r['total_eggs'] for r in detailed_result),
                "hd": round(avg_hd, 4),
                "standard_hen_day_percentage": round(avg_std_hd, 4),
                "actual_feed_consumed": sum(r['actual_feed_consumed'] for r in detailed_result if r.get('actual_feed_consumed') is not None),
                "standard_feed_consumption": sum(r['standard_feed_consumption'] for r in detailed_result if r.get('standard_feed_consumption') is not None),
                "highest_age": max(r['highest_age'] for r in detailed_result),
                "birds_added": sum(r['birds_added'] for r in detailed_result),
            }

    response_content = {
        "details": detailed_result,
        "summary": summary_data
    }

    # Use custom JSON encoder to handle Decimal objects
    return JSONResponse(content=json.loads(json.dumps(response_content, cls=DecimalEncoder)))

def write_daily_report_excel(batches, report_date=None, file_path=None, tenant_id: str = None):
    if report_date is None:
        report_date = date.today()
    if file_path is None:
        file_path = f"daily_report_combined_{tenant_id}.xlsx" if tenant_id else "daily_report_combined.xlsx"

    report_date_str = report_date.strftime("%d-%m-%Y")
    header1 = ["DATE", report_date_str, "", "", "DAILY REPORT", "", "", "", "", "", "", "","", ""]
    # Adjust header1 to match the number of columns in header2
    header2 = ["BATCH", "SHED", "AGE", "OPEN", "MORT", "CULLS", "CLOSING", "TABLE", "JUMBO", "CR", "TOTAL", "HD%", "STD"]

    if os.path.exists(file_path):
        wb = load_workbook(file_path)
        ws = wb.active
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = "Daily Report"

    # Find if today's report already exists and remove it
    found_row = None
    for i in range(ws.max_row, 0, -1):  # Start from last row to first
        row = [cell.value for cell in ws[i]]
        if row and row[0] == "DATE" and row[1] == report_date_str:
            found_row = i
            break


    if found_row:
        # Remove existing block (today's DATE to TOTAL row)
        end_row = found_row
        while end_row <= ws.max_row:
            if ws.cell(row=end_row, column=1).value == "TOTAL":
                break
            end_row += 1
        ws.delete_rows(found_row, end_row - found_row + 1)

    # Append data to bottom
    # Check if the last row is empty and add a blank row for spacing
    last_row_values = [cell.value for cell in ws[ws.max_row]]
    if any(last_row_values):  # if the last row is not completely empty
        ws.append([])         # add a blank row for spacing
        start_row = ws.max_row + 2
    else:
        start_row = ws.max_row + 1

    # Now append header and data
    ws.append(header1)
    ws.append(header2)
    
    # Write batch rows
    total_open = total_mort = total_culls = total_closing = 0
    total_table = total_jumbo = total_cr = total_total = 0
    for batch in batches:
        std_hd = round(float(batch.standard_hen_day_percentage), 4) if getattr(batch, "standard_hen_day_percentage", None) is not None else 0
        hd_val = round(float(batch.hd), 4) if getattr(batch, "hd", None) is not None else 0
        row = [
            batch.batch_no,
            batch.shed_id,
            batch.age,
            batch.opening_count,
            batch.mortality,
            batch.culls,
            batch.closing_count,
            getattr(batch, "table_eggs", 0),
            getattr(batch, "jumbo", 0),
            getattr(batch, "cr", 0),
            getattr(batch, "total", 0),
            hd_val,
            std_hd
        ]
        ws.append(row)
        total_open += batch.opening_count
        total_mort += batch.mortality
        total_culls += batch.culls
        total_closing += batch.closing_count
        total_table += getattr(batch, "table_eggs", 0)
        total_jumbo += getattr(batch, "jumbo", 0)
        total_cr += getattr(batch, "cr", 0)
        total_total += getattr(batch, "total", 0)

    # Calculate weighted HD metrics using the same logic as the API report.
    overall_hd, overall_standard_hd = _weighted_hd_metrics(batches)

    # Write totals row
    ws.append([
        "TOTAL", "", 0, total_open, total_mort, total_culls, total_closing,
        total_table, total_jumbo, total_cr, total_total,
        round(overall_hd, 4),
        round(overall_standard_hd, 4)
    ])

    # Apply formatting
    yellow_fill = PatternFill(start_color="FFFF00", end_color="FFFF00", fill_type="solid")
    red_fill = PatternFill(start_color="FF0000", end_color="FF0000", fill_type="solid")
    orange_red_fill = PatternFill(start_color="FF6600", end_color="FF6600", fill_type="solid") # Closer to the image's orange-red
    bold_font_black = Font(bold=True, color="000000") # Black font for yellow fill
    bold_font_white = Font(bold=True, color="FFFFFF") # White font for red/orange-red fill

     # Formatting for header1 (DATE and DAILY REPORT)
    date_cell = ws.cell(row=start_row, column=1)
    date_cell.fill = yellow_fill
    date_cell.font = bold_font_black

    report_date_cell = ws.cell(row=start_row, column=2)
    report_date_cell.fill = yellow_fill
    report_date_cell.font = bold_font_black

    daily_report_cell = ws.cell(row=start_row, column=5) # Column E (5th column) for "DAILY REPORT"
    daily_report_cell.value = "DAILY REPORT"
    daily_report_cell.fill = red_fill
    daily_report_cell.font = bold_font_white
    # Merge cells for "DAILY REPORT"
    ws.merge_cells(start_row=start_row, start_column=5, end_row=start_row, end_column=len(header2))
    daily_report_cell.alignment = Alignment(horizontal='center', vertical='center')


    # Formatting for header2 (BATCH, SHED, etc.)
    for col_idx, cell in enumerate(ws[start_row + 1]):
        cell.fill = orange_red_fill
        cell.font = bold_font_white
        # Set column width
        ws.column_dimensions[get_column_letter(col_idx + 1)].width = 10 # Adjust width as needed

    # Formatting for Total row
    for cell in ws[ws.max_row]:
        cell.fill = yellow_fill
        cell.font = bold_font_black

    wb.save(file_path)
    return file_path

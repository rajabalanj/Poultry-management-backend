from sqlalchemy import Column, Integer, String, DateTime, ForeignKey, func, case, cast, Date, Numeric, select
from sqlalchemy.orm import relationship
from database import Base
from datetime import datetime
from sqlalchemy.ext.hybrid import hybrid_property
from models.bovanswhitelayerperformance import BovansWhiteLayerPerformance
from models.bv300_layer_performance import BV300LayerPerformance
from models.bv300_rearing_performance import BV300RearingPerformance
from models.highline_performance import HighlinePerformance
from models.batch import Batch
from models.app_config import AppConfig
from sqlalchemy.orm import object_session
from models.composition_usage_history import CompositionUsageHistory
from models.inventory_items import InventoryItem
from decimal import Decimal
from models.audit_mixin import TimestampMixin
import pytz


def _get_standard_source(session, tenant_id, batch_id=None):
    if not tenant_id or not session:
        return "bovans"

    if batch_id is not None:
        batch_source = session.query(Batch.performance_standard_source).filter(
            Batch.id == batch_id,
            Batch.tenant_id == tenant_id
        ).scalar()
        if batch_source and str(batch_source).strip():
            normalized = str(batch_source).strip().lower().replace('-', '').replace('_', '')
            if normalized in ("bv300", "bovans", "highline"):
                return normalized

    config = session.query(AppConfig).filter(
        AppConfig.tenant_id == tenant_id,
        AppConfig.name == "performance_standard_source"
    ).first()
    if not config or not config.value or not str(config.value).strip():
        return "bovans"

    normalized = str(config.value).strip().lower().replace('-', '').replace('_', '')
    if normalized in ("bv300", "bovans", "highline"):
        return normalized

    return "bovans"


def _standard_source_expression(daily_batch_cls):
    tenant_source = select(AppConfig.value).where(
        AppConfig.tenant_id == daily_batch_cls.tenant_id,
        AppConfig.name == "performance_standard_source"
    ).scalar_subquery()
    batch_source = select(Batch.performance_standard_source).where(
        Batch.id == daily_batch_cls.batch_id,
        Batch.tenant_id == daily_batch_cls.tenant_id
    ).scalar_subquery()
    source = func.coalesce(func.nullif(batch_source, ''), func.nullif(tenant_source, ''), "bovans")
    normalized_source = func.replace(func.replace(func.lower(source), '_', ''), '-', '')
    return case(
        (normalized_source == 'bv300', 'bv300'),
        (normalized_source == 'bovans', 'bovans'),
        (normalized_source == 'highline', 'highline'),
        else_='bovans'
    )


def _get_standard_lookup_age(age_in_weeks, source):
    if age_in_weeks is None:
        return None

    try:
        age_in_weeks = int(float(age_in_weeks))
    except (ValueError, TypeError):
        return None

    if source == "bv300":
    # Age below 1 week uses the first rearing standard
        if age_in_weeks < 1:
            return 1

        # Rearing covers week 1-18, layer covers week 19-80
        if age_in_weeks < 18:
            lookup_age = age_in_weeks + 1
            return min(max(lookup_age, 1), 18)
        else:
            lookup_age = age_in_weeks + 1
            return min(max(lookup_age, 19), 80)

    if source == "highline":
        return min(max(age_in_weeks + 1, 1), 100)

    # Default Bovans behavior
    lookup_age = age_in_weeks + 1
    if lookup_age < 1:
        lookup_age = 1
    return min(lookup_age, 100)


def _get_standard_performance(session, tenant_id, age_weeks, batch_id=None):
    source = _get_standard_source(session, tenant_id, batch_id)
    if age_weeks is None:
        return None

    if source == "bv300":
        if age_weeks < 19:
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

    query = session.query(model).filter(model.age_weeks == age_weeks)
    if hasattr(model, "tenant_id"):
        # Match tenant-specific standard first, otherwise fall back to global (tenant_id is NULL) or any row
        standard = query.filter(model.tenant_id == tenant_id).first()
        if not standard:
            standard = query.filter(model.tenant_id.is_(None)).first()
        return standard
    return query.first()


class DailyBatch(Base, TimestampMixin):
    __tablename__ = "daily_batch"
    batch_id = Column(Integer, ForeignKey("batch.id"), primary_key=True)
    tenant_id = Column(String, primary_key=True, index=True)
    batch = relationship("Batch", back_populates="daily_batches")
    shed_id = Column(Integer, ForeignKey("sheds.id"), nullable=True)
    shed = relationship("Shed")
    batch_no = Column(String, nullable=True)
    upload_date = Column(Date, default=lambda: datetime.now(pytz.timezone('Asia/Kolkata')).date())
    batch_date = Column(Date, default=lambda: datetime.now(pytz.timezone('Asia/Kolkata')).date(), primary_key=True)
    age = Column(Numeric(4, 1))
    opening_count = Column(Integer)
    mortality = Column(Integer, default=0)
    culls = Column(Integer, default=0)
    table_eggs = Column(Integer, default=0)
    jumbo = Column(Integer, default=0)
    cr = Column(Integer, default=0)
    notes = Column(String, nullable=True)
    birds_added = Column(Integer, default=0)

    @hybrid_property
    def total_eggs(self):
        return (self.table_eggs or 0) + (self.jumbo or 0) + (self.cr or 0)

    @total_eggs.expression
    def total_eggs(cls):
        return func.coalesce(cls.table_eggs, 0) + func.coalesce(cls.jumbo, 0) + func.coalesce(cls.cr, 0)

    @hybrid_property
    def closing_count(self):
        return (self.opening_count or 0) + (self.birds_added or 0) - ((self.mortality or 0) + (self.culls or 0))

    @closing_count.expression
    def closing_count(cls):
        return func.coalesce(cls.opening_count, 0) + func.coalesce(cls.birds_added, 0) - (func.coalesce(cls.mortality, 0) + func.coalesce(cls.culls, 0))

    @hybrid_property
    def hd(self):
        # For instance context, calculate directly using the instance values
        closing_count = self.opening_count + (self.birds_added or 0) - ((self.mortality or 0) + (self.culls or 0))
        if closing_count is not None and closing_count > 0:
            total_eggs = (self.table_eggs or 0) + (self.jumbo or 0) + (self.cr or 0)
            return total_eggs / closing_count
        return 0

    @hd.expression
    def hd(cls):
        return case(
            (cls.closing_count.isnot(None) & (cls.closing_count > 0), cls.total_eggs / cls.closing_count),
            else_=0
        )
    
    @hybrid_property
    def standard_hen_day_percentage(self):
        session = object_session(self)
        if not session:
            return None

        try:
            age_in_weeks = int(float(self.age))
        except (ValueError, TypeError):
            return None

        source = _get_standard_source(session, self.tenant_id, self.batch_id)
        # bv300 rearing has no lay_percent — only layer phase does
        if source in ("bv300", "highline") and age_in_weeks < 18:
            return None

        lookup_age = _get_standard_lookup_age(age_in_weeks, source)
        standard_performance = _get_standard_performance(
            session, self.tenant_id, lookup_age, self.batch_id
        )

        if not standard_performance:
            return None

        if hasattr(standard_performance, "lay_percent"):
            return standard_performance.lay_percent

        return None

    @standard_hen_day_percentage.expression
    def standard_hen_day_percentage(cls):
        from sqlalchemy import select, Integer, case, cast, func, or_

        standard_source = _standard_source_expression(cls)

        age_in_weeks_expr = cast(cls.age, Integer)
        bovans_lookup_age = case(
            (age_in_weeks_expr < 1, 1),
            (age_in_weeks_expr >= 100, 100),
            else_=age_in_weeks_expr + 1
        )
        bv300_lookup_age = case(
            (age_in_weeks_expr < 18, case((age_in_weeks_expr < 1, 1), else_=age_in_weeks_expr + 1)),
            else_=case((age_in_weeks_expr < 19, 19), else_=case((age_in_weeks_expr > 80, 80), else_=age_in_weeks_expr + 1))
        )

        lookup_age_expr = case(
            (standard_source == 'bv300', bv300_lookup_age),
            else_=bovans_lookup_age
        )

        bv300_layer_lay = select(BV300LayerPerformance.lay_percent).where(
            BV300LayerPerformance.age_weeks == lookup_age_expr,
            or_(
                BV300LayerPerformance.tenant_id == cls.tenant_id,
                BV300LayerPerformance.tenant_id.is_(None)
            )
        ).order_by(case((BV300LayerPerformance.tenant_id == cls.tenant_id, 0), else_=1)).limit(1).scalar_subquery()

        bovans_lay = select(BovansWhiteLayerPerformance.lay_percent).where(
            BovansWhiteLayerPerformance.age_weeks == lookup_age_expr,
            or_(
                BovansWhiteLayerPerformance.tenant_id == cls.tenant_id,
                BovansWhiteLayerPerformance.tenant_id.is_(None)
            )
        ).order_by(case((BovansWhiteLayerPerformance.tenant_id == cls.tenant_id, 0), else_=1)).limit(1).scalar_subquery()

        bv300_lay = case((age_in_weeks_expr < 18, None), else_=bv300_layer_lay)
        highline_lay = select(HighlinePerformance.lay_percent).where(
            HighlinePerformance.age_weeks == lookup_age_expr,
        ).limit(1).scalar_subquery()
        highline_lay = case((age_in_weeks_expr < 18, None), else_=highline_lay)

        return case(
            (standard_source == 'bv300', bv300_lay),
            (standard_source == 'highline', highline_lay),
            else_=bovans_lay
        )
    
    @hybrid_property
    def standard_feed_in_grams(self):
        session = object_session(self)
        if not session:
            return None

        try:
            age_in_weeks = int(float(self.age))
        except (ValueError, TypeError):
            return None

        source = _get_standard_source(session, self.tenant_id, self.batch_id)
        lookup_age = _get_standard_lookup_age(age_in_weeks, source)
        standard_performance = _get_standard_performance(
            session, self.tenant_id, lookup_age, self.batch_id
        )

        if not standard_performance or not hasattr(standard_performance, "feed_intake_per_day_g"):
            return None

        return standard_performance.feed_intake_per_day_g

    @standard_feed_in_grams.expression
    def standard_feed_in_grams(cls):
        from sqlalchemy import select, case, cast, Integer, func, or_

        standard_source = _standard_source_expression(cls)

        age_in_weeks_expr = cast(cls.age, Integer)
        bovans_lookup_age = case(
            (age_in_weeks_expr < 1, 1),
            (age_in_weeks_expr >= 100, 100),
            else_=age_in_weeks_expr + 1
        )
        bv300_lookup_age = case(
            (age_in_weeks_expr < 18, case((age_in_weeks_expr < 1, 1), else_=age_in_weeks_expr + 1)),
            else_=case((age_in_weeks_expr < 19, 19), else_=case((age_in_weeks_expr > 80, 80), else_=age_in_weeks_expr + 1))
        )

        lookup_age_expr = case(
            (standard_source == 'bv300', bv300_lookup_age),
            else_=bovans_lookup_age
        )

        bv300_rearing_feed = select(BV300RearingPerformance.feed_intake_per_day_g).where(
            BV300RearingPerformance.age_weeks == lookup_age_expr,
            or_(
                BV300RearingPerformance.tenant_id == cls.tenant_id,
                BV300RearingPerformance.tenant_id.is_(None)
            )
        ).order_by(case((BV300RearingPerformance.tenant_id == cls.tenant_id, 0), else_=1)).limit(1).scalar_subquery()

        bv300_layer_feed = select(BV300LayerPerformance.feed_intake_per_day_g).where(
            BV300LayerPerformance.age_weeks == lookup_age_expr,
            or_(
                BV300LayerPerformance.tenant_id == cls.tenant_id,
                BV300LayerPerformance.tenant_id.is_(None)
            )
        ).order_by(case((BV300LayerPerformance.tenant_id == cls.tenant_id, 0), else_=1)).limit(1).scalar_subquery()

        bovans_feed = select(BovansWhiteLayerPerformance.feed_intake_per_day_g).where(
            BovansWhiteLayerPerformance.age_weeks == lookup_age_expr,
            or_(
                BovansWhiteLayerPerformance.tenant_id == cls.tenant_id,
                BovansWhiteLayerPerformance.tenant_id.is_(None)
            )
        ).order_by(case((BovansWhiteLayerPerformance.tenant_id == cls.tenant_id, 0), else_=1)).limit(1).scalar_subquery()

        bv300_feed = case((lookup_age_expr <= 18, bv300_rearing_feed), else_=bv300_layer_feed)
        highline_feed = select(HighlinePerformance.feed_intake_per_day_g).where(
            HighlinePerformance.age_weeks == lookup_age_expr,
        ).limit(1).scalar_subquery()

        return case(
            (standard_source == 'bv300', bv300_feed),
            (standard_source == 'highline', highline_feed),
            else_=bovans_feed
        )

    @hybrid_property
    def standard_feed_in_kg(self):
        if self.standard_feed_in_grams is not None:
            return self.standard_feed_in_grams / 1000
        return None

    @standard_feed_in_kg.expression
    def standard_feed_in_kg(cls):
        return case(
            (cls.standard_feed_in_grams.isnot(None), cls.standard_feed_in_grams / 1000),
            else_=None
        )

    @hybrid_property
    def batch_type(self):
        if self.age < 8:
            return 'Chick'
        elif self.age <= 17:
            return 'Grower'
        elif self.age > 17:
            return 'Layer'
        
    @batch_type.expression
    def batch_type(cls):
        return case(
            (cls.age < 8, 'Chick'),
            (cls.age <= 17, 'Grower'),
            else_='Layer'
        )
        
    @hybrid_property
    def feed_in_grams(self):
        session = object_session(self)
        if not session:
            return 0

        total_feed_kg = Decimal(0)
        
        usages = session.query(CompositionUsageHistory).filter(
            CompositionUsageHistory.batch_id == self.batch_id,
            func.date(CompositionUsageHistory.used_at) == self.batch_date
        ).all()

        for usage in usages:
            for item_in_comp in usage.items:
                if item_in_comp.item_category == 'Feed':
                    # Calculate net feed after wastage is lost
                    base_feed = Decimal(str(item_in_comp.weight)) * Decimal(usage.times)
                    wastage_multiplier = Decimal('1') - (Decimal(str(item_in_comp.wastage_percentage or 0)) / Decimal('100'))
                    total_feed_kg += base_feed * wastage_multiplier

        return float(total_feed_kg * 1000)

    @feed_in_grams.expression
    def feed_in_grams(cls):
        from models.composition_usage_item import CompositionUsageItem
        from sqlalchemy import select

        return func.coalesce(
            select(
                func.sum(
                    case(
                        (CompositionUsageItem.item_category == 'Feed',
                         CompositionUsageItem.weight * CompositionUsageHistory.times * 1000 * (1 - func.coalesce(CompositionUsageItem.wastage_percentage, 0) / 100)),
                        else_=0
                    )
                )
            ).select_from(CompositionUsageHistory).join(
                CompositionUsageItem,
                CompositionUsageHistory.id == CompositionUsageItem.usage_history_id
            ).where(
                CompositionUsageHistory.batch_id == cls.batch_id,
                func.date(CompositionUsageHistory.used_at) == cls.batch_date
            ).correlate(cls).scalar_subquery(),
            0
        )


    @hybrid_property
    def feed_in_kg(self):
        return self.feed_in_grams / 1000 if self.feed_in_grams is not None else 0
    
    @feed_in_kg.expression
    def feed_in_kg(cls):
        return case(
            (cls.feed_in_grams.isnot(None), cls.feed_in_grams / 1000),
            else_=0
        )

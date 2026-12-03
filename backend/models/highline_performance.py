from database import Base
from sqlalchemy import DECIMAL, Column, Integer


class HighlinePerformance(Base):
    __tablename__ = "highline_performance"

    age_weeks = Column(Integer, primary_key=True, index=True)
    lay_percent = Column(DECIMAL(5, 2), nullable=True)
    eggs_per_bird_cum = Column(DECIMAL(7, 2), nullable=True)
    mortality_cum_percent = Column(DECIMAL(5, 2), nullable=False)
    feed_intake_cum_kg = Column(DECIMAL(7, 2), nullable=False)
    feed_intake_per_day_g = Column(Integer, nullable=False)
    body_weight_g = Column(Integer, nullable=False)

    @property
    def livability_percent(self):
        return 100 - self.mortality_cum_percent

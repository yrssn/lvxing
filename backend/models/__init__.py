"""Import all mappings so Base.metadata contains every application table."""
from .base import Base
from .system import User, AppSetting
from .bidding import QueryParam, QueryHistory, BiddingRecord
from .tasks import ScrapeTask, TaskParam, TaskRunLog
from .xiamenair import XiamenQuery, XiamenOffer, XiamenTask, XiamenTaskLog

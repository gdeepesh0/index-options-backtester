from __future__ import annotations
import argparse,os,sys,time,json,re,threading,asyncio as aio,signal,pyotp,random
if __name__ == '__main__':
    sys.modules['strategy'] = sys.modules['__main__']
import math as _m
from scipy.stats import norm
from datetime import datetime,timedelta as td,date as dtdate,timezone as tz
from collections import defaultdict
from dataclasses import dataclass
from enum import Enum,auto

def get_lot(cfg, symbol):
    if not symbol: return 65
    ix=next((idx for idx in cfg.get('INDICES',{}) if symbol.startswith(idx)), symbol)

from .config import *

class SD(Enum):BUY=auto();SELL=auto()
class OT(Enum):MARKET=auto();LIMIT=auto();SL=auto()
class OS(Enum):INITIATED=1;PENDING_NEW=2;OPEN=3;PARTIAL_FILL=4;PENDING_MODIFY=5;FILLED=6;CANCELLED=7;REJECTED=8;PENDING_CANCEL=9
class SG(Enum):FNO=auto();EQUITY=auto()
class PR(Enum):NRML=auto();MIS=auto()
class VL(Enum):DAY=auto();IOC=auto()
@dataclass
class QT:bid:float;ask:float;ltp:float;volume:int;oi:int;iv:float=0
@dataclass
class MS:clear_cash:float;net_margin_used:float;collateral_used:float;collateral_available:float
@dataclass
class OE:ref_id:str;symbol:str;exchange:str;seg:SG;qty:int;filled_qty:int=0;price:float=0;avg_fill_price:float=0;side:SD=SD.BUY;otype:OT=OT.LIMIT;state:OS=OS.INITIATED;broker_id:str="";is_exit:bool=False;strategy_id:str="";twap_index:int=0;expected_debit:float=0;last_fill_ts:float=0;mod_count:int=0;unknown_flag:bool=False;expiry:str="";chase_anchor:float=0;product:PR=PR.NRML;created_at:float=0.0;group_id:str=""
@dataclass
class SS:strategy_id:str;module:int;underlying:str;legs:list;opportunity_score:int=0;capital_required:float=0;expiry:str=""


__all__ = [n for n in dir() if not n.startswith('__')]

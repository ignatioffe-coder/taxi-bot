"""Offline chronological check for MOVENTA forecasts, never uses production DB.

Usage: BOT_TOKEN=test-bot-token python tools/forecast_backtest.py anonymous.json
Input JSON: {"reports":[{district, coefficient, timestamp, user_id: "pseudonym"}],
"shifts":[{user_key:"pseudonym",district,vehicle_type,started_at,timestamp,
             hours_worked,gross_income,tips, cash_expenses_known, ... expense fields,
             orders_count,orders_count_known}]}
Timestamps in Moscow local time or ISO with offset. For courier shifts, timestamp
must be the time the final record became available, not the shift start.
Use cash_expenses_known=false or null for unknown costs. Omitted flags retain legacy handling.
Only aggregate results are printed; use synthetic or independently anonymized
data, without addresses, names, real Telegram identifiers or screenshot texts.
"""
from collections import defaultdict
from datetime import timedelta
import argparse
import json
import math
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("BOT_TOKEN", "test-bot-token")
from demand_forecasting import build_forecast, _parse_timestamp, _canonical_vehicle_type
from config import MOSCOW_DISTRICTS

DISTRICTS = set(MOSCOW_DISTRICTS)
COST_FIELDS = ("fuel_cost","commission_cost","maintenance_cost","other_cost",
               "rental_cost","insurance_cost","tax_cost","charging_cost","connectivity_cost")

def finite(value):
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    return number if math.isfinite(number) else None

class Metrics:
    def __init__(self):
        self.observed = self.model = self.baseline = 0
        self.paired = []
    def add(self, actual, model, naive):
        self.observed += 1
        self.model += model is not None
        self.baseline += naive is not None
        if model is not None and naive is not None:
            self.paired.append((abs(model-actual), abs(naive-actual)))
    def result(self):
        n=len(self.paired)
        return {"observed":self.observed,"model_coverage":round(self.model/self.observed,3) if self.observed else None,
                "baseline_coverage":round(self.baseline/self.observed,3) if self.observed else None,
                "paired":n,"model_mae_paired":round(sum(p[0] for p in self.paired)/n,3) if n else None,
                "baseline_mae_paired":round(sum(p[1] for p in self.paired)/n,3) if n else None}

def backtest_taxi(reports):
    records=[]
    for row in reports:
        if not isinstance(row,dict): continue
        timestamp=_parse_timestamp(row.get("timestamp")); coeff=finite(row.get("coefficient"))
        if timestamp is None or coeff is None or not 0.5<=coeff<=5 or row.get("district") not in DISTRICTS:
            continue
        records.append((timestamp,row["district"],str(row.get("user_id") or "unknown"),coeff,row))
    records.sort(key=lambda item:item[0])
    # Each evaluation target is a one-hour observation window [cutoff+1h, cutoff+2h).
    # Every training report must have been available by cutoff.
    windows=defaultdict(lambda:defaultdict(list))
    for timestamp,district,reporter,coeff,_ in records:
        cutoff=timestamp.replace(minute=0,second=0,microsecond=0)-timedelta(hours=1)
        windows[(cutoff,district)][reporter].append(coeff)
    by_time=defaultdict(list)
    for (cutoff,district), reporter_data in windows.items():
        means=[sum(values)/len(values) for values in reporter_data.values()]
        by_time[cutoff].append((district,sum(means)/len(means)))
    metrics=Metrics()
    for cutoff,districts in sorted(by_time.items()):
        past=[row for row in records if cutoff-timedelta(days=30)<=row[0]<=cutoff]
        if not past:
            # No data was available when an actual forecast would have run.
            for _,actual in districts: metrics.add(actual,None,None)
            continue
        forecast=build_forecast("taxi",{"reports":[row[4] for row in past]},now=cutoff)
        predictions={item["district"]:finite(item.get("predicted_coefficient")) for item in forecast["items"]}
        latest={}
        for timestamp,district,_,coeff,_ in past:
            if timestamp>=cutoff-timedelta(hours=2): latest[district]=coeff
        for district,actual in districts: metrics.add(actual,predictions.get(district),latest.get(district))
    return metrics.result()

def cash_rate(row):
    if "cash_expenses_known" in row and row["cash_expenses_known"] != 1:
        return None
    hours=finite(row.get("hours_worked")); gross=finite(row.get("gross_income"))
    values=[finite(row.get(k,0) or 0) for k in COST_FIELDS]
    tips=finite(row.get("tips",0) or 0)
    if hours is None or hours<=0 or gross is None or tips is None or any(v is None for v in values):return None
    return (gross+tips-sum(values))/hours

def order_rate(row):
    hours=finite(row.get("hours_worked")); count=finite(row.get("orders_count"))
    if not row.get("orders_count_known") or hours is None or hours<=0 or count is None or count<0:return None
    return count/hours

def backtest_courier(shifts):
    groups=defaultdict(list)
    for row in shifts:
        if not isinstance(row,dict) or not row.get("user_key") or row.get("district") not in DISTRICTS: continue
        start=_parse_timestamp(row.get("started_at")); available=_parse_timestamp(row.get("timestamp"))
        if start is None or available is None or available<start:continue
        groups[str(row["user_key"])].append((start,available,row))
    metrics={"net_income_per_hour":Metrics(),"orders_per_hour":Metrics()}
    for rows in groups.values():
        rows.sort(key=lambda x:x[0])
        for cutoff,_,actual_row in rows:
            vehicle=_canonical_vehicle_type(actual_row.get("vehicle_type"))
            past=[r for start,available,r in rows if start<cutoff and available<=cutoff and cutoff-timedelta(days=90)<=start]
            forecast_rows = [row for row in past if cash_rate(row) is not None]
            forecast=build_forecast("courier",{"shifts":forecast_rows,"vehicle_type":vehicle},now=cutoff)
            item=next((v for v in forecast.get("items",[]) if v.get("district")==actual_row["district"] and v.get("sample_count")),None)
            matched=[r for r in past if r.get("district")==actual_row["district"] and _canonical_vehicle_type(r.get("vehicle_type"))==vehicle]
            matched.sort(key=lambda r:_parse_timestamp(r["timestamp"]))
            for metric, calc in (("net_income_per_hour",cash_rate),("orders_per_hour",order_rate)):
                # Report coverage separately for every metric with an observation,
                # including forecasts which ranked a different kind of metric.
                actual=calc(actual_row)
                if actual is None:continue
                model=finite(item.get("ranking_rate")) if item and item.get("metric_type")==metric else None
                valid=[calc(r) for r in matched]
                naive=next((v for v in reversed(valid) if v is not None),None)
                metrics[metric].add(actual,model,naive)
    return {metric:counts.result() for metric,counts in metrics.items()}

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input",type=Path,help="JSON with anonymized history, no production data")
    args=parser.parse_args()
    obj=json.loads(args.input.read_text(encoding="utf-8"))
    report={"scope":"offline chronological check; no external signals; not a live accuracy claim",
            "taxi_coefficient":backtest_taxi(obj.get("reports",[])),
            "courier":backtest_courier(obj.get("shifts",[]))}
    print(json.dumps(report,ensure_ascii=False,indent=2))

if __name__=="__main__": main()

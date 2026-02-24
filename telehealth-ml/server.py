"""
Telehealth ML — FastAPI REST Server
"""

import json
import logging
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import boto3
from boto3.dynamodb.conditions import Key
import pandas as pd

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# ── Ensure project root is on sys.path ─────────────────────────
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

from config import FULL_RESULTS_PATH
from models.inference import InferenceEngine
from alerts.alert_engine import AlertEngine
from doctor_briefing.briefing_agent import BriefingAgent

# ── Logging ────────────────────────────────────────────────────
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("telehealth.server")

# ── DynamoDB (uses EC2 IAM role automatically) ────────────────
dynamodb = boto3.resource("dynamodb", region_name="us-east-1")
table = dynamodb.Table("TelehealthVitals")

# ── App-wide singletons ────────────────────────────────────────
_engine: Optional[InferenceEngine] = None
_alert_engine = AlertEngine()
_briefing_agent: Optional[BriefingAgent] = None


# ── Lifespan ───────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    global _engine, _briefing_agent

    logger.info("Loading ML model...")
    try:
        _engine = InferenceEngine()
        logger.info("✅ InferenceEngine ready")
    except Exception as e:
        logger.error("❌ Could not load model: %s", e)

    try:
        _briefing_agent = BriefingAgent()
        logger.info("✅ BriefingAgent ready")
    except Exception as e:
        logger.warning("BriefingAgent init warning: %s", e)

    yield


# ── FastAPI App ────────────────────────────────────────────────
app = FastAPI(
    title="Telehealth ML API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ══════════════════════════════════════════════════════════════
# Schemas
# ══════════════════════════════════════════════════════════════

class VitalsPayload(BaseModel):
    patientId: str
    heartRate: float
    spo2: float
    systolicBP: float
    diastolicBP: float
    temperature: float


class InferencePayload(BaseModel):
    patientId: str


# ══════════════════════════════════════════════════════════════
# Routes
# ══════════════════════════════════════════════════════════════

@app.get("/")
def health():
    return {
        "status": "ok",
        "model_loaded": _engine is not None,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── 1️⃣ Submit Vitals → Store in DynamoDB ─────────────────────
from decimal import Decimal

@app.post("/vitals")
def submit_vitals(payload: VitalsPayload):

    def to_decimal(val):
        return Decimal(str(val))

    record = {
        "patientId": payload.patientId,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "heartRate": to_decimal(payload.heartRate),
        "spo2": to_decimal(payload.spo2),
        "systolicBP": to_decimal(payload.systolicBP),
        "diastolicBP": to_decimal(payload.diastolicBP),
        "temperature": to_decimal(payload.temperature),
    }

    table.put_item(Item=record)

    return {
        "status": "saved",
        "patientId": payload.patientId
    }


# ── 2️⃣ Run Inference Using DynamoDB Data ─────────────────────
@app.post("/inference")
def run_inference(payload: InferencePayload):

    if _engine is None:
        raise HTTPException(503, detail="Model not loaded.")

    response = table.query(
        KeyConditionExpression=Key("patientId").eq(payload.patientId)
    )

    history_list = response.get("Items", [])

    if not history_list:
        return {
            "riskLevel": "LOW",
            "anomalyDetected": False,
            "combinedRiskScore": 0.0,
            "reasons": ["No vitals found for this patient."],
            "patientId": payload.patientId,
        }

    # Sort by timestamp (latest first)
    history_list = sorted(
        history_list,
        key=lambda x: x["timestamp"],
        reverse=True
    )

    latest = history_list[0]
    history_df = pd.DataFrame(history_list[1:]) if len(history_list) > 1 else None

    try:
        result = _engine.predict(latest, history=history_df)

        return {
            "riskLevel": result.get("riskLevel", "LOW"),
            "anomalyDetected": bool(result.get("anomalyDetected", False)),
            "combinedRiskScore": float(result.get("combinedRiskScore", 0.0)),
            "reasons": result.get("reasons", []),
            "patientId": payload.patientId,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source": "live-dynamodb",
        }

    except Exception as e:
        logger.error("Inference error: %s", e)
        raise HTTPException(500, detail="Inference failed")
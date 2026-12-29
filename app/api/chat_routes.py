from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.crud.procurement_crud import get_analysis_chat_data
from app.database.database import get_db
from app.database.models import RFQRecord, User
from app.dependencies.auth_dependencies import get_current_user
from app.services.llm_services import ask_groq
from app.services.rag_service import ask_chatbot
from app.services.scoring import calculate_line_item_subtotal


router = APIRouter(
    prefix="/chat",
    tags=["Chat"]
)


DatabaseSession = Annotated[
    Session,
    Depends(get_db)
]


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatRequest(BaseModel):
    query: str
    analysis_id: int
    top_k: int = Field(default=8, ge=1, le=15)
    chat_history: Optional[list[ChatMessage]] = Field(default=None)


class GroqLLM:
    def invoke(self, prompt: str) -> str:
        return ask_groq(prompt)


def _vendor_subtotal(vendor_data: dict) -> float:
    record = vendor_data["record"]
    subtotal = record.subtotal
    if subtotal is None or subtotal == 0:
        quotation = record.structured_data or {}
        subtotal = calculate_line_item_subtotal(
            quotation.get("line_items") or []
        )
    return subtotal


def _format_structured_analysis(analysis: dict | None) -> str:
    if analysis is None:
        return ""

    lines = []
    vendor_subtotals = {
        vendor_data["vendor_name"].casefold(): _vendor_subtotal(vendor_data)
        for vendor_data in analysis["vendors"]
    }
    rfq = analysis["rfq"]
    rfq_data = rfq.structured_data or {}
    lines.append(f"RFQ: {rfq.rfq_title}")

    for label, key in (
        ("Department", "department"),
        ("Required delivery days", "required_delivery_days"),
        ("Required warranty months", "required_warranty_months"),
    ):
        value = rfq_data.get(key, getattr(rfq, key, None))
        if value is not None:
            lines.append(f"{label}: {value}")

    comparison = analysis["comparison"]
    if comparison is not None:
        lines.append(f"Best vendor: {comparison.best_vendor}")
        lines.append(f"Final decision: {comparison.final_decision}")
        if comparison.executive_summary:
            lines.append(f"Executive summary: {comparison.executive_summary}")

        scoring_result = comparison.scoring_result or {}
        rankings = scoring_result.get("rankings", [])
        for ranking in rankings:
            details = []
            for label, key in (
                ("rank", "rank"),
                ("total", "subtotal"),
                ("final score", "final_score"),
                ("price score", "price_score"),
                ("delivery score", "delivery_score"),
                ("compliance score", "compliance_score"),
                ("warranty score", "warranty_score"),
                ("past rating score", "past_rating_score"),
            ):
                value = ranking.get(key)
                if key == "subtotal" and value in (None, 0):
                    value = vendor_subtotals.get(
                        str(ranking.get("vendor_name", "")).casefold()
                    )
                if value is not None:
                    details.append(f"{label}: {value}")
            if details and ranking.get("vendor_name"):
                lines.append(
                    f"Ranking — {ranking['vendor_name']}: "
                    + "; ".join(details)
                )

        recommendation = comparison.ai_recommendation or {}
        risks = recommendation.get("risks")
        if risks:
            lines.append("Stored risks: " + "; ".join(str(risk) for risk in risks))

    for vendor_data in analysis["vendors"]:
        record = vendor_data["record"]
        quotation = record.structured_data or {}
        subtotal = _vendor_subtotal(vendor_data)
        details = [
            f"total: {subtotal}",
            f"rank: {record.rank}",
            f"final score: {record.final_score}",
            f"compliance: {record.compliance_percentage}%",
        ]
        for label, key in (
            ("delivery days", "delivery_days"),
            ("warranty months", "warranty_months"),
            ("payment terms days", "payment_terms_days"),
        ):
            if quotation.get(key) is not None:
                details.append(f"{label}: {quotation[key]}")
        lines.append(
            f"Vendor — {vendor_data['vendor_name']}: "
            + "; ".join(details)
        )

        compliance = record.compliance_report or {}
        compliance_details = [
            f"{key}: {compliance[key]}"
            for key in (
                "delivery_match",
                "warranty_match",
                "passed_checks",
                "total_checks",
            )
            if compliance.get(key) is not None
        ]
        if compliance.get("compliance_percentage") is not None:
            compliance_details.append(
                f"compliance percentage: {compliance['compliance_percentage']}%"
            )
        if compliance_details:
            lines.append(
                f"Stored compliance — {vendor_data['vendor_name']}: "
                + "; ".join(compliance_details)
            )

    return "\n".join(lines).strip()


@router.post("/ask")
def ask_procurement_chatbot(
    payload: ChatRequest,
    db: DatabaseSession,
    current_user: Annotated[
        User,
        Depends(get_current_user)
    ]
):
    if not payload.query.strip():
        raise HTTPException(
            status_code=400,
            detail="Query cannot be empty."
        )

    is_admin = str(current_user.role).casefold() == "admin"
    analysis_user_id = current_user.id
    if is_admin:
        analysis_user_id = db.query(RFQRecord.user_id).filter(
            RFQRecord.id == payload.analysis_id
        ).scalar()

    analysis = None
    if analysis_user_id is not None:
        analysis = get_analysis_chat_data(
            db=db,
            user_id=analysis_user_id,
            analysis_id=payload.analysis_id,
        )
    structured_data = _format_structured_analysis(analysis)
    chat_history = [
        {
            "role": message.role,
            "content": message.content[:2000],
        }
        for message in (payload.chat_history or [])[-6:]
    ]

    return ask_chatbot(
        query=payload.query,
        user_id=current_user.id,
        llm=GroqLLM(),
        analysis_id=payload.analysis_id,
        top_k=payload.top_k,
        structured_data=structured_data,
        chat_history=chat_history,
        db=db,
        allow_cross_user_chunks=is_admin and analysis_user_id is not None,
    )

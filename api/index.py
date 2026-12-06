import os
import re
import hmac
import base64
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bson import ObjectId
from bson.errors import InvalidId
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, Field

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

MONGO_URI = os.getenv("MONGODB_URI")
ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD", "")
REVIEW_SALT = os.getenv("REVIEW_SALT", "organic-smile")
MAX_PENDING_REVIEWS = 300  # حد أقصى للتعليقات اللي مستنية موافقة (حماية من الإغراق)

client = AsyncIOMotorClient(MONGO_URI)
db = client.organic_smile


# ---------- الحماية: كل مسارات /admin محتاجة الباسورد ----------
def require_admin(x_admin_key: str = Header(default="")):
    ok = bool(ADMIN_PASSWORD) and hmac.compare_digest(
        x_admin_key.encode("utf-8"), ADMIN_PASSWORD.encode("utf-8")
    )
    if not ok:
        raise HTTPException(status_code=401, detail="Unauthorized")


# ---------- الموديلات ----------
class Product(BaseModel):
    name: str
    name_en: str = ""
    description: str = ""
    description_en: str = ""
    category: str
    sizes: List[Any] = []
    images: List[str] = []
    isActive: bool = True


class Settings(BaseModel):
    texts: Dict[str, Dict[str, str]] = {}
    ads: Dict[str, List[str]] = {}
    whatsapp: str = ""


# ---------- موديلات التقييمات ----------
class ReviewIn(BaseModel):
    """تقييم جاي من الزائر — بيتسجل غير منشور لحد ما الأدمن يوافق."""
    name: str = Field(max_length=200)
    product: str = Field(default="", max_length=400)
    rating: int = Field(ge=1, le=5)
    text: str = Field(max_length=3000)
    website: str = ""  # حقل مخفي: لو اتملى يبقى بوت


class ReviewAdmin(BaseModel):
    name: str = Field(max_length=200)
    city: str = Field(default="", max_length=200)
    product: str = Field(default="", max_length=400)
    product_en: str = Field(default="", max_length=400)
    rating: int = Field(ge=1, le=5)
    text: str = Field(max_length=3000)
    text_en: str = Field(default="", max_length=3000)
    date: str = ""
    approved: bool = True
    pinned: bool = False


class ReviewPatch(BaseModel):
    name: Optional[str] = Field(default=None, max_length=200)
    city: Optional[str] = Field(default=None, max_length=200)
    product: Optional[str] = Field(default=None, max_length=400)
    product_en: Optional[str] = Field(default=None, max_length=400)
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    text: Optional[str] = Field(default=None, max_length=3000)
    text_en: Optional[str] = Field(default=None, max_length=3000)
    date: Optional[str] = None
    approved: Optional[bool] = None
    pinned: Optional[bool] = None


def serialize(doc: dict) -> dict:
    doc["_id"] = str(doc["_id"])
    return doc


def to_object_id(pid: str) -> ObjectId:
    try:
        return ObjectId(pid)
    except (InvalidId, TypeError):
        raise HTTPException(status_code=400, detail="Invalid id")


# ---------- أدوات التقييمات ----------
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def clean_text(value: Any, max_len: int) -> str:
    """بيشيل الرموز الغريبة ويقص النص على الحد المسموح."""
    return _CTRL.sub(" ", str(value or "")).strip()[:max_len]


def today_str() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def clean_date(value: Any) -> str:
    v = str(value or "").strip()
    return v if _DATE.match(v) else today_str()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    ip = fwd.split(",")[0].strip() if fwd else ""
    if not ip and request.client:
        ip = request.client.host
    return ip or "unknown"


def ip_hash(ip: str) -> str:
    # بنخزن بصمة مش الـ IP نفسه
    return hashlib.sha256((REVIEW_SALT + ip).encode("utf-8")).hexdigest()


def public_review(doc: dict) -> dict:
    """الحقول اللي بتظهر للزوار فقط."""
    return {
        "name": doc.get("name", ""),
        "city": doc.get("city", ""),
        "product": doc.get("product", ""),
        "product_en": doc.get("product_en", ""),
        "rating": doc.get("rating", 5),
        "text": doc.get("text", ""),
        "text_en": doc.get("text_en", ""),
        "date": doc.get("date", ""),
        "pinned": bool(doc.get("pinned", False)),
    }


def admin_review(doc: dict) -> dict:
    out = public_review(doc)
    out["_id"] = str(doc["_id"])
    out["approved"] = bool(doc.get("approved", False))
    created = doc.get("createdAt")
    out["createdAt"] = created.isoformat() if hasattr(created, "isoformat") else ""
    return out


REVIEW_SORT = [("pinned", -1), ("date", -1), ("createdAt", -1)]


# ---------- مسارات عامة (المتجر) ----------
@app.get("/")
def read_root():
    return {"status": "Public API is running"}


PUBLIC_BASE = os.getenv("PUBLIC_BASE", "https://organic-smile-public-api.vercel.app")
CACHE_PUBLIC = "public, max-age=30, s-maxage=60, stale-while-revalidate=300"
CACHE_IMAGE = "public, max-age=31536000, s-maxage=31536000, immutable"


def decode_data_uri(s: str):
    try:
        head, b64 = s.split(",", 1)
        mime = head[5:].split(";")[0] or "image/jpeg"
        return mime, base64.b64decode(b64)
    except Exception:
        return None, None


def lighten(doc: dict) -> dict:
    """الصور المحفوظة base64 بتتحول لروابط خفيفة (الرقم = طول الصورة، بيتغير لما الصورة تتغير)"""
    pid = str(doc["_id"])
    imgs = []
    for i, img in enumerate(doc.get("images", [])):
        if isinstance(img, int):
            imgs.append(f"{PUBLIC_BASE}/api/img/{pid}/{i}?v={img}")
        else:
            imgs.append(img)
    doc["images"] = imgs
    return doc


@app.get("/api/products")
async def get_products(response: Response):
    response.headers["Cache-Control"] = CACHE_PUBLIC
    # قاعدة البيانات ما بتبعتش بايتات الصور خالص هنا، بس طولها
    pipeline = [
        {"$match": {"isActive": {"$ne": False}}},
        {"$addFields": {"images": {"$map": {
            "input": {"$ifNull": ["$images", []]},
            "as": "im",
            "in": {"$cond": [
                {"$regexMatch": {"input": "$$im", "regex": "^data:image"}},
                {"$strLenBytes": "$$im"},
                "$$im",
            ]},
        }}}},
    ]
    products = []
    async for doc in db.products.aggregate(pipeline):
        products.append(lighten(serialize(doc)))
    return products


@app.get("/api/img/{pid}/{idx}")
async def product_image(pid: str, idx: int):
    if idx < 0 or idx > 50:
        raise HTTPException(status_code=404, detail="Image not found")
    doc = await db.products.find_one({"_id": to_object_id(pid)}, {"images": {"$slice": [idx, 1]}})
    images = (doc or {}).get("images", [])
    if not images:
        raise HTTPException(status_code=404, detail="Image not found")
    mime, data = decode_data_uri(images[0])
    if not data:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(content=data, media_type=mime, headers={"Cache-Control": CACHE_IMAGE})


@app.get("/api/settings")
async def get_settings(response: Response):
    response.headers["Cache-Control"] = CACHE_PUBLIC
    doc = await db.settings.find_one({"_id": "site"}, {"_id": 0})
    return doc or {"texts": {}, "ads": {}, "whatsapp": ""}


# ---------- مسارات الأدمن (محمية) ----------
@app.get("/admin/check", dependencies=[Depends(require_admin)])
def admin_check():
    return {"ok": True}


@app.get("/admin/products", dependencies=[Depends(require_admin)])
async def admin_list_products():
    products = []
    async for doc in db.products.find({}):
        products.append(serialize(doc))
    return products


@app.post("/admin/products", dependencies=[Depends(require_admin)])
async def admin_add_product(product: Product):
    result = await db.products.insert_one(product.dict())
    return {"message": "Product added successfully", "id": str(result.inserted_id)}


@app.put("/admin/products/{pid}", dependencies=[Depends(require_admin)])
async def admin_update_product(pid: str, product: Product):
    result = await db.products.update_one({"_id": to_object_id(pid)}, {"$set": product.dict()})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    return {"message": "Product updated successfully"}


@app.delete("/admin/products/{pid}", dependencies=[Depends(require_admin)])
async def admin_delete_product(pid: str):
    result = await db.products.delete_one({"_id": to_object_id(pid)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Product not found")
    return {"message": "Product deleted successfully"}


@app.put("/admin/settings", dependencies=[Depends(require_admin)])
async def admin_save_settings(settings: Settings):
    await db.settings.replace_one({"_id": "site"}, {"_id": "site", **settings.dict()}, upsert=True)
    return {"message": "Settings saved"}


# ---------- التقييمات: مسارات عامة ----------
@app.get("/api/reviews")
async def get_reviews(response: Response):
    """التقييمات المنشورة فقط (اللي الأدمن وافق عليها)."""
    response.headers["Cache-Control"] = CACHE_PUBLIC
    reviews = []
    async for doc in db.reviews.find({"approved": True}).sort(REVIEW_SORT):
        reviews.append(public_review(doc))
    return reviews


@app.post("/api/reviews")
async def submit_review(review: ReviewIn, request: Request):
    """استقبال تقييم جديد. بيتخزن غير منشور ومبيظهرش غير بعد موافقة الأدمن."""
    if review.website.strip():  # بوت: نرد بنجاح وهمي من غير ما نخزن
        return {"ok": True}

    name = clean_text(review.name, 60)
    text = clean_text(review.text, 600)
    if not name or not text:
        raise HTTPException(status_code=422, detail="Invalid review")

    now = datetime.now(timezone.utc)
    h = ip_hash(client_ip(request))
    if await db.reviews.count_documents({"ipHash": h, "createdAt": {"$gte": now - timedelta(seconds=60)}}) > 0:
        raise HTTPException(status_code=429, detail="Too many requests")
    if await db.reviews.count_documents({"ipHash": h, "createdAt": {"$gte": now - timedelta(hours=1)}}) >= 3:
        raise HTTPException(status_code=429, detail="Too many requests")
    if await db.reviews.count_documents({"approved": False}) >= MAX_PENDING_REVIEWS:
        raise HTTPException(status_code=429, detail="Too many pending reviews")

    await db.reviews.insert_one({
        "name": name,
        "city": "",
        "product": clean_text(review.product, 80),
        "product_en": "",
        "rating": review.rating,
        "text": text,
        "text_en": "",
        "date": today_str(),
        "approved": False,
        "pinned": False,
        "ipHash": h,
        "createdAt": now,
    })
    return {"ok": True}


# ---------- التقييمات: مسارات الأدمن (محمية) ----------
@app.get("/admin/reviews", dependencies=[Depends(require_admin)])
async def admin_list_reviews():
    reviews = []
    async for doc in db.reviews.find({}).sort([("createdAt", -1)]):
        reviews.append(admin_review(doc))
    return reviews


@app.post("/admin/reviews", dependencies=[Depends(require_admin)])
async def admin_add_review(review: ReviewAdmin):
    """إضافة تعليق يدويًا (مثلًا وصلك على واتساب)."""
    doc = {
        "name": clean_text(review.name, 60),
        "city": clean_text(review.city, 40),
        "product": clean_text(review.product, 80),
        "product_en": clean_text(review.product_en, 80),
        "rating": review.rating,
        "text": clean_text(review.text, 600),
        "text_en": clean_text(review.text_en, 600),
        "date": clean_date(review.date),
        "approved": review.approved,
        "pinned": review.pinned,
        "ipHash": "",
        "createdAt": datetime.now(timezone.utc),
    }
    if not doc["name"] or not doc["text"]:
        raise HTTPException(status_code=422, detail="Invalid review")
    result = await db.reviews.insert_one(doc)
    return {"message": "Review added", "id": str(result.inserted_id)}


@app.put("/admin/reviews/{rid}", dependencies=[Depends(require_admin)])
async def admin_update_review(rid: str, patch: ReviewPatch):
    data = patch.dict(exclude_unset=True)
    limits = {"name": 60, "city": 40, "product": 80, "product_en": 80, "text": 600, "text_en": 600}
    for key, limit in limits.items():
        if key in data and data[key] is not None:
            data[key] = clean_text(data[key], limit)
    if "date" in data:
        data["date"] = clean_date(data["date"])
    data = {k: v for k, v in data.items() if v is not None}
    if ("name" in data and not data["name"]) or ("text" in data and not data["text"]):
        raise HTTPException(status_code=422, detail="Invalid review")
    if not data:
        raise HTTPException(status_code=400, detail="Nothing to update")
    result = await db.reviews.update_one({"_id": to_object_id(rid)}, {"$set": data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="Review not found")
    return {"message": "Review updated"}


@app.delete("/admin/reviews/{rid}", dependencies=[Depends(require_admin)])
async def admin_delete_review(rid: str):
    result = await db.reviews.delete_one({"_id": to_object_id(rid)})
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Review not found")
    return {"message": "Review deleted"}

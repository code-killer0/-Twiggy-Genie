from typing import Optional, List, Dict, Any, Literal
from pydantic import BaseModel, Field


DietType = Literal["veg", "jain", "eggetarian", "nonveg"]


class SignupRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    email: str = Field(..., min_length=3, max_length=200)
    password: str = Field(..., min_length=4, max_length=200)
    city: str = "Bengaluru"
    address: Optional[str] = None
    diet: str = "veg"
    allergens: List[str] = Field(default_factory=list)
    budget: float = 500.0


class LoginRequest(BaseModel):
    email: str
    password: str


class ProfileUpdateRequest(BaseModel):
    name: Optional[str] = None
    city: Optional[str] = None
    address: Optional[str] = None
    diet: Optional[str] = None
    allergens: Optional[List[str]] = None
    budget: Optional[float] = None
    lat: Optional[float] = None
    lng: Optional[float] = None


class EvalTokenRequest(BaseModel):
    diet: str = "veg"
    allergens: List[str] = Field(default_factory=list)
    city: str = "Bengaluru"
    budget: float = 500.0
    address: Optional[str] = None


class AddToCartRequest(BaseModel):
    dish_id: str
    quantity: int = Field(default=1, ge=1, le=50)
    replace_cart: bool = False


class UpdateCartItemRequest(BaseModel):
    quantity: int = Field(..., ge=0, le=50)


class PreviewOrderRequest(BaseModel):
    delivery_address: Optional[str] = None
    confirm_above_2000: bool = False


class PlaceOrderRequest(BaseModel):
    confirmation_id: str
    delivery_address: Optional[str] = None
    confirm_high_value: bool = False


class CancelOrderRequest(BaseModel):
    reason: Optional[str] = "Cancelled by user"


class ChatRequest(BaseModel):
    message: str
    thread_id: Optional[str] = None


class TTSRequest(BaseModel):
    text: str
    voice: Optional[str] = "en-IN-NeerjaNeural"


class TitleRequest(BaseModel):
    message: str


class UserPublic(BaseModel):
    user_id: str
    name: str
    email: str
    city: str
    address: str
    lat: float
    lng: float
    diet: str
    allergens: List[str]
    budget: float

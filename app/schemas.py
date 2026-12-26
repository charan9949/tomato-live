from decimal import Decimal
from typing import Any, Literal
from pydantic import BaseModel, Field, AliasChoices, model_validator


class Coordinates(BaseModel):
    lat: float = Field(ge=-85.05112878, le=85.05112878, validation_alias=AliasChoices("lat", "latitude"))
    lng: float = Field(ge=-180, le=180, validation_alias=AliasChoices("lng", "lon", "longitude"))


class ActorRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=1000)
    restaurants: int = Field(default=0, ge=0, le=1000)
    customers: int = Field(default=0, ge=0, le=1000)
    near: Coordinates
    rider_capacity: int = Field(default=2, ge=1, le=20)


class OrderCreate(BaseModel):
    restaurant_id: str = Field(min_length=1, max_length=100, validation_alias=AliasChoices("restaurant_id", "restaurantId"))
    customer_id: str | None = Field(default=None, validation_alias=AliasChoices("customer_id", "customerId"))
    total: Decimal | None = Field(default=None, gt=0, le=1000000, decimal_places=2, validation_alias=AliasChoices("total", "amount"))
    pickup: Coordinates | None = Field(default=None, validation_alias=AliasChoices("pickup", "pickup_location", "restaurant_location", "pickupLocation"))
    delivery: Coordinates | None = Field(default=None, validation_alias=AliasChoices("delivery", "dropoff", "drop_off", "delivery_location", "dropoff_location", "customer_location", "destination", "drop", "delivery_address", "deliveryLocation", "dropoffLocation"))
    items: list[dict[str, Any]] = Field(default_factory=list, max_length=200)

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if not isinstance(data, dict):
            return data
        d = dict(data)
        for name, prefixes in (("pickup", ("pickup", "restaurant")), ("delivery", ("delivery", "dropoff", "drop", "customer"))):
            if name not in d:
                for prefix in prefixes:
                    if f"{prefix}_lat" in d and f"{prefix}_lng" in d:
                        d[name] = {"lat": d[f"{prefix}_lat"], "lng": d[f"{prefix}_lng"]}
                        break
                    if f"{prefix}Lat" in d and f"{prefix}Lng" in d:
                        d[name] = {"lat": d[f"{prefix}Lat"], "lng": d[f"{prefix}Lng"]}
                        break
        return d


class StatusUpdate(BaseModel):
    status: Literal["PLACED", "ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"] = Field(validation_alias=AliasChoices("status", "new_status"))

    @model_validator(mode="before")
    @classmethod
    def normalize(cls, data):
        if isinstance(data, dict):
            d = dict(data)
            for key in ("status", "new_status"):
                if isinstance(d.get(key), str):
                    d[key] = d[key].upper().replace("CANCELED", "CANCELLED")
            return d
        return data


class PaymentData(BaseModel):
    order_id: str
    amount: Decimal = Field(gt=0, le=1000000, decimal_places=2)


class PaymentEvent(BaseModel):
    id: str = Field(min_length=1, max_length=200)
    type: Literal["payment.succeeded"]
    data: PaymentData


class SupportRequest(BaseModel):
    order_id: str = Field(validation_alias=AliasChoices("order_id", "orderId"))
    question: str = Field(min_length=1, max_length=1000, validation_alias=AliasChoices("question", "message", "query"))

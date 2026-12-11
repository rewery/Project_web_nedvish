from database import db


class Apartment(db.Model):
    __tablename__ = "apartments"

    id = db.Column(db.String(80), primary_key=True)
    city = db.Column(db.String(120), nullable=False)
    rooms = db.Column(db.Integer, nullable=False)
    price = db.Column(db.BigInteger, nullable=False)
    area = db.Column(db.Float, nullable=False)

    building_condition = db.Column(db.String(255), nullable=True)
    metro_note = db.Column(db.Text, nullable=True)
    kindergarten_minutes = db.Column(db.Integer, nullable=True)
    school_minutes = db.Column(db.Integer, nullable=True)
    center_km = db.Column(db.Float, nullable=True)
    metro_minutes = db.Column(db.Integer, nullable=True)

    # Дополнительные поля. Для старых записей остаются NULL, пока данные
    # об этажах не будут загружены из источника объявлений.
    floor = db.Column(db.Integer, nullable=True)
    total_floors = db.Column(db.Integer, nullable=True)

    source = db.Column(db.String(50), nullable=False, default="demo")

    # Поля для будущего импорта полноценных объявлений и районной аналитики.
    address = db.Column(db.String(500), nullable=True)
    district = db.Column(db.String(160), nullable=True)
    building_type = db.Column(db.String(120), nullable=True)
    year_built = db.Column(db.Integer, nullable=True)
    description = db.Column(db.Text, nullable=True)
    photos = db.Column(db.JSON, nullable=False, default=list)
    listing_url = db.Column(db.Text, nullable=True)
    source_id = db.Column(db.String(160), nullable=True)
    latitude = db.Column(db.Float, nullable=True)
    longitude = db.Column(db.Float, nullable=True)
    listing_status = db.Column(db.String(30), nullable=False, default="active")
    source_updated_at = db.Column(db.DateTime(timezone=True), nullable=True)
    neighborhood_data = db.Column(db.JSON, nullable=True)
    neighborhood_checked_at = db.Column(db.DateTime(timezone=True), nullable=True)

    def to_dict(self):
        return {
            "id": self.id,
            "city": self.city,
            "rooms": self.rooms,
            "price": self.price,
            "area": self.area,
            "building_condition": self.building_condition,
            "metro_note": self.metro_note,
            "kindergarten_minutes": self.kindergarten_minutes,
            "school_minutes": self.school_minutes,
            "center_km": self.center_km,
            "metro_minutes": self.metro_minutes,
            "floor": self.floor,
            "total_floors": self.total_floors,
            "source": self.source,
            "address": self.address,
            "district": self.district,
            "building_type": self.building_type,
            "year_built": self.year_built,
            "description": self.description,
            "photos": self.photos or [],
            "listing_url": self.listing_url,
            "source_id": self.source_id,
            "latitude": self.latitude,
            "longitude": self.longitude,
            "listing_status": self.listing_status,
            "source_updated_at": self.source_updated_at.isoformat() if self.source_updated_at else None,
            "neighborhood_data": self.neighborhood_data,
            "neighborhood_checked_at": self.neighborhood_checked_at.isoformat() if self.neighborhood_checked_at else None,
        }

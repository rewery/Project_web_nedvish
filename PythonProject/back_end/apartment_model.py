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
        }

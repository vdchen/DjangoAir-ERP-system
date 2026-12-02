from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework_simplejwt.tokens import RefreshToken

from .models import CustomerProfile, User, UserRole


def _validate_strong_password(value: str, *, user: User | None = None) -> str:
    try:
        validate_password(value, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError(list(exc.messages)) from exc
    return value


class UserSerializer(serializers.ModelSerializer):
    balance = serializers.SerializerMethodField()
    staff_rank = serializers.IntegerField(read_only=True)
    social_providers = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = [
            "id",
            "email",
            "first_name",
            "last_name",
            "role",
            "staff_rank",
            "is_active",
            "date_joined",
            "balance",
            "social_providers",
        ]
        read_only_fields = ["id", "date_joined", "staff_rank", "balance", "social_providers"]

    def get_balance(self, obj: User) -> str | None:
        try:
            profile = obj.customer_profile
        except CustomerProfile.DoesNotExist:
            return None
        return str(profile.balance) if profile else None

    def get_social_providers(self, obj: User) -> list[str]:
        # Uses prefetch_related cache instead of firing N+1 .values_list() queries
        return [sa.provider for sa in obj.social_accounts.all()]


class GoogleOAuthLoginSerializer(serializers.Serializer):
    id_token = serializers.CharField(required=False, allow_blank=True, default="")
    dev_mock = serializers.BooleanField(required=False, default=False)
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    first_name = serializers.CharField(required=False, allow_blank=True, default="")
    last_name = serializers.CharField(required=False, allow_blank=True, default="")


class LoginSerializer(serializers.Serializer):
    email = serializers.EmailField()
    password = serializers.CharField(write_only=True)

    def validate(self, attrs: dict) -> dict:
        user = authenticate(email=attrs["email"], password=attrs["password"])
        if not user:
            raise serializers.ValidationError("Invalid email or password.")
        if not user.is_active:
            raise serializers.ValidationError("Account is disabled.")
        refresh = RefreshToken.for_user(user)
        return {
            "access": str(refresh.access_token),
            "refresh": str(refresh),
            "user": UserSerializer(user).data,
        }


class LogoutSerializer(serializers.Serializer):
    refresh = serializers.CharField(write_only=True)


class PasswordChangeSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, min_length=8)

    def validate_new_password(self, value: str) -> str:
        user = self.context.get("user")
        return _validate_strong_password(value, user=user)


class PasswordResetRequestSerializer(serializers.Serializer):
    email = serializers.EmailField()


class PasswordResetConfirmSerializer(serializers.Serializer):
    uid = serializers.CharField()
    token = serializers.CharField()
    new_password = serializers.CharField(write_only=True, min_length=8)

    def validate_new_password(self, value: str) -> str:
        return _validate_strong_password(value)


class CustomerRegisterSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)
    phone = serializers.CharField(required=False, allow_blank=True)
    passport_number = serializers.CharField(required=False, allow_blank=True)

    class Meta:
        model = User
        fields = ["email", "password", "first_name", "last_name", "phone", "passport_number"]

    def validate_password(self, value: str) -> str:
        candidate = User(
            email=self.initial_data.get("email", ""),
            first_name=self.initial_data.get("first_name", ""),
            last_name=self.initial_data.get("last_name", ""),
        )
        return _validate_strong_password(value, user=candidate)

    def create(self, validated_data: dict) -> User:
        phone = validated_data.pop("phone", "")
        passport_number = validated_data.pop("passport_number", "")
        password = validated_data.pop("password")
        user = User.objects.create_user(password=password, role=UserRole.CUSTOMER, **validated_data)
        CustomerProfile.objects.update_or_create(
            user=user, defaults={"phone": phone, "passport_number": passport_number}
        )
        return user


class StaffCreateSerializer(serializers.ModelSerializer):
    password = serializers.CharField(write_only=True, min_length=8)
    role = serializers.ChoiceField(
        choices=[
            (UserRole.GATE_MANAGER, "Gate Manager"),
            (UserRole.CHECKIN_MANAGER, "Check-in Manager"),
        ]
    )

    class Meta:
        model = User
        fields = ["id", "email", "password", "first_name", "last_name", "role"]
        read_only_fields = ["id"]

    def validate_password(self, value: str) -> str:
        candidate = User(
            email=self.initial_data.get("email", ""),
            first_name=self.initial_data.get("first_name", ""),
            last_name=self.initial_data.get("last_name", ""),
        )
        return _validate_strong_password(value, user=candidate)

    def create(self, validated_data: dict) -> User:
        password = validated_data.pop("password")
        return User.objects.create_user(password=password, is_staff=True, **validated_data)

"""
app/exceptions.py
──────────────────
Domain exceptions — each has an HTTP status code and a stable
error_code string the Android client can branch on.
"""
from __future__ import annotations

from fastapi import HTTPException, status


class AppException(HTTPException):
    error_code: str = "INTERNAL_ERROR"

    def __init__(self, detail: str, status_code: int = status.HTTP_400_BAD_REQUEST):
        super().__init__(status_code=status_code, detail=detail)


# ── Auth ──────────────────────────────────────────────────────────────────────
class InvalidCredentialsError(AppException):
    error_code = "INVALID_CREDENTIALS"
    def __init__(self): super().__init__("Invalid email or password.", status.HTTP_401_UNAUTHORIZED)

class TokenExpiredError(AppException):
    error_code = "TOKEN_EXPIRED"
    def __init__(self): super().__init__("Token has expired.", status.HTTP_401_UNAUTHORIZED)

class InvalidTokenError(AppException):
    error_code = "INVALID_TOKEN"
    def __init__(self): super().__init__("Invalid or malformed token.", status.HTTP_401_UNAUTHORIZED)

class AdminAccessDeniedError(AppException):
    error_code = "ADMIN_ACCESS_DENIED"
    def __init__(self): super().__init__("Admin access required.", status.HTTP_403_FORBIDDEN)

# ── User ──────────────────────────────────────────────────────────────────────
class UserNotFoundError(AppException):
    error_code = "USER_NOT_FOUND"
    def __init__(self): super().__init__("User not found.", status.HTTP_404_NOT_FOUND)

class EmailAlreadyExistsError(AppException):
    error_code = "EMAIL_EXISTS"
    def __init__(self): super().__init__("An account with this email already exists.", status.HTTP_409_CONFLICT)

class AccountSuspendedError(AppException):
    error_code = "ACCOUNT_SUSPENDED"
    def __init__(self): super().__init__("This account has been suspended.", status.HTTP_403_FORBIDDEN)

class TrialExpiredError(AppException):
    error_code = "TRIAL_EXPIRED"
    def __init__(self): super().__init__("Your free trial has expired. Please upgrade to continue.", status.HTTP_403_FORBIDDEN)

# ── Storage / Upload ──────────────────────────────────────────────────────────
class StorageQuotaExceededError(AppException):
    error_code = "STORAGE_QUOTA_EXCEEDED"
    def __init__(self): super().__init__("Storage quota exceeded. Delete files or upgrade your plan.", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

class DailyUploadLimitError(AppException):
    error_code = "DAILY_UPLOAD_LIMIT_EXCEEDED"
    def __init__(self): super().__init__("Daily upload limit of 5 GB reached. Resets every 24 hours.", status.HTTP_429_TOO_MANY_REQUESTS)

class FileSizeLimitError(AppException):
    error_code = "FILE_SIZE_LIMIT_EXCEEDED"
    def __init__(self): super().__init__("File size exceeds the 1 GB limit for free accounts.", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

class BlockedExtensionError(AppException):
    error_code = "BLOCKED_EXTENSION"
    def __init__(self, ext: str): super().__init__(f"File type '{ext}' is not allowed for security reasons.", status.HTTP_422_UNPROCESSABLE_ENTITY)

class FileNotFoundError(AppException):
    error_code = "FILE_NOT_FOUND"
    def __init__(self): super().__init__("File not found.", status.HTTP_404_NOT_FOUND)

class FileOwnershipError(AppException):
    error_code = "FILE_ACCESS_DENIED"
    def __init__(self): super().__init__("You do not have permission to access this file.", status.HTTP_403_FORBIDDEN)

class FileAlreadyInTrashError(AppException):
    error_code = "FILE_IN_TRASH"
    def __init__(self): super().__init__("File is already in trash.", status.HTTP_409_CONFLICT)

class UploadVerificationError(AppException):
    error_code = "UPLOAD_VERIFICATION_FAILED"
    def __init__(self): super().__init__("Could not verify file on storage. Please retry the upload.", status.HTTP_502_BAD_GATEWAY)

class StorageServiceError(AppException):
    error_code = "STORAGE_SERVICE_ERROR"
    def __init__(self, detail: str = "Storage service error. Please try again."): super().__init__(detail, status.HTTP_502_BAD_GATEWAY)


# ── Contacts ──────────────────────────────────────────────────────────────────
class ContactNotFoundError(AppException):
    error_code = "CONTACT_NOT_FOUND"
    def __init__(self): super().__init__("Contact not found.", status.HTTP_404_NOT_FOUND)


# ── Profile Picture ───────────────────────────────────────────────────────────
class InvalidProfilePictureTypeError(AppException):
    error_code = "INVALID_PROFILE_PICTURE_TYPE"
    def __init__(self): super().__init__("Profile picture must be a JPEG, PNG, or WEBP image.", status.HTTP_422_UNPROCESSABLE_ENTITY)

class ProfilePictureTooLargeError(AppException):
    error_code = "PROFILE_PICTURE_TOO_LARGE"
    def __init__(self, max_bytes: int):
        mb = max_bytes // (1024 * 1024)
        super().__init__(f"Profile picture exceeds the {mb} MB limit.", status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)

class ProfilePictureNotFoundError(AppException):
    error_code = "PROFILE_PICTURE_NOT_FOUND"
    def __init__(self): super().__init__("No profile picture is set for this account.", status.HTTP_404_NOT_FOUND)

class InvalidProfilePictureKeyError(AppException):
    error_code = "INVALID_PROFILE_PICTURE_KEY"
    def __init__(self): super().__init__("This upload key does not belong to your account.", status.HTTP_403_FORBIDDEN)


# ── Payments ──────────────────────────────────────────────────────────────────
class InvalidPurchaseTokenError(AppException):
    error_code = "INVALID_PURCHASE_TOKEN"
    def __init__(self): super().__init__(
        "Purchase token could not be verified with Google Play. "
        "Ensure the purchase was completed successfully.",
        status.HTTP_400_BAD_REQUEST,
    )

class SubscriptionNotActiveError(AppException):
    error_code = "SUBSCRIPTION_NOT_ACTIVE"
    def __init__(self): super().__init__(
        "The subscription is not in an active state on Google Play.",
        status.HTTP_402_PAYMENT_REQUIRED,
    )
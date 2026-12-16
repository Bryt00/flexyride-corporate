"""
Document OCR & Compliance Verification Engine for FlexyRide Corporate.
Provides automated extraction of DVLA certificate numbers, vehicle plates,
issue/expiry dates, and issuing authorities from uploaded PDFs and images.
Uses pdfplumber for digital PDFs and OpenCV + Tesseract OCR for scanned images.
"""

import io
import re
import logging
from datetime import datetime, date
from typing import Dict, Any, Tuple, Optional
from django.utils import timezone

logger = logging.getLogger(__name__)

# Check for OpenCV
try:
    import cv2
    import numpy as np
    HAS_OPENCV = True
except ImportError:
    HAS_OPENCV = False

# Check for PIL
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

# Check for pytesseract
try:
    import pytesseract
    HAS_PYTESSERACT = True
except ImportError:
    HAS_PYTESSERACT = False

# Check for pdfplumber
try:
    import pdfplumber
    HAS_PDFPLUMBER = True
except ImportError:
    HAS_PDFPLUMBER = False


def preprocess_image_for_ocr(image_bytes: bytes) -> Optional[Any]:
    """
    Applies computer vision filters (grayscale, bilateral denoising, Otsu's thresholding)
    to clean up vehicle document scans and smartphone camera photos.
    """
    if not (HAS_OPENCV and HAS_PIL):
        return None

    try:
        nparr = np.frombuffer(image_bytes, np.uint8)
        img = cv2.imdecode(nparr, cv2.IMREAD_COLOR)
        if img is None:
            return None

        # 1. Grayscale
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

        # 2. Resize if small
        h, w = gray.shape[:2]
        if w < 1000:
            scale = 1000 / w
            gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)

        # 3. Bilateral filter to remove paper grain and camera noise while preserving text edges
        denoised = cv2.bilateralFilter(gray, 9, 75, 75)

        # 4. Otsu's binarization: black text on crisp white background
        _, thresh = cv2.threshold(denoised, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

        return thresh
    except Exception as e:
        logger.warning(f"Error in OpenCV preprocessing: {e}")
        return None


def extract_raw_text(file_obj_or_bytes: Any, filename: str = '') -> Tuple[str, str]:
    """
    Extracts raw text from a document file.
    1. For PDFs: first uses pdfplumber to extract native digital text.
    2. If text is sparse or file is an image: uses OpenCV + Tesseract OCR.
    Returns: (extracted_text, method_used)
    """
    # Normalize bytes
    if hasattr(file_obj_or_bytes, 'read'):
        file_obj_or_bytes.seek(0)
        file_bytes = file_obj_or_bytes.read()
        file_obj_or_bytes.seek(0)
    elif isinstance(file_obj_or_bytes, bytes):
        file_bytes = file_obj_or_bytes
    else:
        return "", "unsupported_input"

    lower_name = filename.lower()
    is_pdf = lower_name.endswith('.pdf') or file_bytes.startswith(b'%PDF')

    # 1. Handle PDF
    if is_pdf and HAS_PDFPLUMBER:
        try:
            with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
                full_text = []
                for page in pdf.pages[:3]:  # Check first 3 pages
                    t = page.extract_text()
                    if t:
                        full_text.append(t)
                joined_text = "\n".join(full_text).strip()
                if len(joined_text) >= 25:
                    return joined_text, "pdfplumber_digital"
        except Exception as e:
            logger.info(f"pdfplumber extraction failed or not a text PDF: {e}")

    # 2. Handle Image or Scanned Document via Tesseract OCR
    if HAS_PYTESSERACT:
        try:
            # Check if tesseract binary can be executed
            preprocessed = preprocess_image_for_ocr(file_bytes)
            if preprocessed is not None:
                ocr_text = pytesseract.image_to_string(preprocessed, config='--oem 3 --psm 6')
                if len(ocr_text.strip()) > 10:
                    return ocr_text.strip(), "tesseract_opencv_preprocessed"

            # Fallback direct PIL read
            if HAS_PIL:
                pil_img = Image.open(io.BytesIO(file_bytes))
                ocr_text = pytesseract.image_to_string(pil_img)
                if len(ocr_text.strip()) > 10:
                    return ocr_text.strip(), "tesseract_pil_direct"
        except Exception as e:
            logger.warning(f"Tesseract OCR failed or binary missing: {e}")
            return "", f"ocr_unavailable: {str(e)}"

    return "", "no_text_extracted"


def parse_date_string(date_str: str) -> Optional[str]:
    """
    Attempts to parse multiple date formats (DD/MM/YYYY, YYYY-MM-DD, DD-Mon-YYYY)
    into standard ISO YYYY-MM-DD format for HTML5 date inputs.
    """
    clean = re.sub(r'[^\w/-]', '', date_str.strip())
    clean = clean.replace('-', '/').replace('.', '/')
    formats = [
        "%d/%m/%Y", "%d/%m/%y",
        "%Y/%m/%d", "%m/%d/%Y",
        "%d/%b/%Y", "%d/%B/%Y"
    ]
    for fmt in formats:
        try:
            dt = datetime.strptime(clean, fmt).date()
            # Basic sanity check (between 2000 and 2050)
            if 2000 <= dt.year <= 2050:
                return dt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def parse_dvla_document_text(text: str) -> Dict[str, Any]:
    """
    Entity extraction regex engine designed specifically for Ghanaian DVLA,
    Ministry of Transport, and commercial fleet regulatory documentation.
    """
    results: Dict[str, Any] = {
        "document_number": None,
        "registration_number": None,
        "issue_date": None,
        "expiry_date": None,
        "issuing_authority": None,
        "is_expired": False,
        "days_until_expiry": None,
        "raw_text_snippet": text[:300] if text else "",
    }

    if not text:
        return results

    # 1. Document / Certificate Number
    # Matches patterns like DVLA-RW-2024-88492, VRD-2024-4821, DVLA-OP-2023-EXCOBA, NO: 89412
    cert_patterns = [
        r'(?:Certificate\s+Number|Cert(?:ificate)?\s*No|Doc(?:ument)?\s*No|Licence\s*No|Policy\s*No|Ref\s*No|Serial\s*No)[^:\w\n]*[:\s#]+([A-Z0-9/-]{5,30})',
        r'\b(DVLA-[A-Z]{2}-\d{4}-\w+)\b',
        r'\b(VRD-\d{4}-\w+)\b',
        r'\b(RW-\w+-\d+)\b',
    ]
    for cp in cert_patterns:
        m = re.search(cp, text, re.IGNORECASE)
        if m:
            val = m.group(1).strip().strip('-/.,#')
            if len(val) >= 4 and not re.match(r'^\d{4}$', val):  # avoid matching year only
                results["document_number"] = val
                break

    # 2. Ghanaian Vehicle Registration Plate Number
    # Format: 2 letters (GN, GE, GW, GS, GT, GR, AS, BA, VR, ER, CR, NR, UE, UW, etc.), 1-4 digits, 2-digit year
    plate_patterns = [
        # Explicit label match
        r'(?:Reg(?:istration)?(?:\s+No)?|Plate(?:\s+No)?|Vehicle\s+No|Registration\s+Mark)[^:\w\n]*[:\s]+([A-Z]{2}[-\s]?\d{1,4}[-\s]?\d{2})\b',
        # Standalone Ghanaian plate syntax with regional prefix: G[A-Z], AS, BA, CR, ER, VR, NR, UE, UW, etc.
        r'\b(G[A-Z]|AS|BA|CR|ER|VR|NR|UE|UW|SR|WR|OT|BE|WN)[-\s]?(\d{1,4})[-\s]?(\d{2})\b',
    ]
    for pp in plate_patterns:
        m = re.search(pp, text, re.IGNORECASE)
        if m:
            groups = m.groups()
            if len(groups) == 1:
                clean_plate = re.sub(r'\s+', '-', groups[0].strip()).upper()
                results["registration_number"] = clean_plate
            elif len(groups) == 3:
                results["registration_number"] = f"{groups[0]}-{groups[1]}-{groups[2]}".upper()
            break

    # 3. Expiry Date
    expiry_patterns = [
        r'(?:Valid\s+Until(?:\s*\([^)]*\))?|Expiry\s+Date|Expires|Expiry|Due\s+Date|Valid\s+Through)[^:\d\n]*[:\s]+([0-9]{1,2}[/-][0-9]{1,2}[/-][0-9]{2,4})',
        r'(?:Valid\s+Until|Expires)[^:\d\n]*[:\s]+([0-9]{1,2}\s+[A-Za-z]{3,9}\s+[0-9]{4})',
    ]
    for ep in expiry_patterns:
        m = re.search(ep, text, re.IGNORECASE)
        if m:
            parsed = parse_date_string(m.group(1))
            if parsed:
                results["expiry_date"] = parsed
                break

    # 4. Issue / Inspection Date
    issue_patterns = [
        r'(?:Date\s+of\s+Examination|Issue\s+Date|Date\s+of\s+Issue|Issued\s+On|Inspection\s+Date)[^:\d\n]*[:\s]+([0-9]{1,2}[/-][0-9]{1,2}[/-][0-9]{2,4})',
        r'(?:Date\s+of\s+Issue|Issued\s+On)[^:\d\n]*[:\s]+([0-9]{1,2}\s+[A-Za-z]{3,9}\s+[0-9]{4})',
    ]
    for ip in issue_patterns:
        m = re.search(ip, text, re.IGNORECASE)
        if m:
            parsed = parse_date_string(m.group(1))
            if parsed:
                results["issue_date"] = parsed
                break

    # 5. Issuing Authority
    text_upper = text.upper()
    if 'DVLA' in text_upper or 'DRIVER AND VEHICLE LICENSING' in text_upper:
        if 'VEHICLE TESTING' in text_upper or 'TESTING CENTRE' in text_upper or 'TESTING STATION' in text_upper:
            results["issuing_authority"] = "DVLA Vehicle Testing Center"
        else:
            results["issuing_authority"] = "DVLA Ghana"
    elif 'MINISTRY OF TRANSPORT' in text_upper:
        results["issuing_authority"] = "Ministry of Transport Ghana"
    elif 'GHANA REVENUE AUTHORITY' in text_upper or 'GRA' in text_upper:
        results["issuing_authority"] = "Ghana Revenue Authority"
    elif 'INSURANCE' in text_upper:
        # Check for Ghanaian insurers
        for insurer in ['ENTERPRISE INSURANCE', 'SIC INSURANCE', 'HOLLARD', 'STAR ASSURANCE', 'VANGUARD']:
            if insurer in text_upper:
                results["issuing_authority"] = insurer.title()
                break
        if not results["issuing_authority"]:
            results["issuing_authority"] = "Licensed Commercial Insurer"

    # 6. Expiry calculations
    if results["expiry_date"]:
        try:
            exp_date = datetime.strptime(results["expiry_date"], "%Y-%m-%d").date()
            today = timezone.now().date()
            days_left = (exp_date - today).days
            results["days_until_expiry"] = days_left
            results["is_expired"] = days_left < 0
        except Exception:
            pass

    return results


def scan_compliance_document(file_obj_or_bytes: Any, filename: str = '') -> Dict[str, Any]:
    """
    Main entry point for scanning compliance documents.
    Returns structured entity dictionary, method, and processing metadata.
    """
    raw_text, method = extract_raw_text(file_obj_or_bytes, filename=filename)
    parsed_data = parse_dvla_document_text(raw_text)

    # Compute parsing quality / confidence
    fields_found = sum(
        1 for k in ['document_number', 'registration_number', 'expiry_date', 'issuing_authority']
        if parsed_data.get(k)
    )

    if fields_found >= 3:
        confidence = "HIGH"
    elif fields_found >= 1:
        confidence = "MEDIUM"
    else:
        confidence = "LOW"

    return {
        "success": bool(raw_text.strip()),
        "method": method,
        "confidence": confidence,
        "fields_found_count": fields_found,
        "data": parsed_data,
        "text_length": len(raw_text),
    }


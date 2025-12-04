import fitz  # PyMuPDF
import re
import json

from langchain_core.documents import Document


class LandLawChunkerFinal:
    def __init__(self, pdf_path):
        self.pdf_path = pdf_path
        try:
            self.doc = fitz.open(pdf_path)
        except Exception as e:
            raise ValueError(f"Không thể mở file PDF: {e}")

        self.law_id = "133/VBHN-VPQH"
        self.chunks = []

        # State variables (Hierarchy)
        self.current_chapter = {"id": None, "title": None}
        self.current_section = {"id": None, "title": None}

        # [MỚI] Kho lưu trữ Footnote theo trang: { page_num: "nội dung footnote" }
        self.page_footnotes_map = {}

    def get_page_content_and_footnotes(self, page):
        """
        Trả về 2 giá trị:
        1. clean_text: Nội dung chính (cỡ chữ to)
        2. footnote_text: Nội dung chú thích (cỡ chữ nhỏ)
        """

        blocks = page.get_text(
            "dict",
            flags=fitz.TEXT_PRESERVE_LIGATURES | fitz.TEXT_PRESERVE_WHITESPACE,
        )["blocks"]
        clean_text = ""
        footnote_text = ""

        # Ngưỡng cỡ chữ phân loại
        FONT_SIZE_THRESHOLD = 12

        for b in blocks:
            if "lines" in b:
                for l in b["lines"]:
                    line_clean = ""
                    line_note = ""
                    for s in l["spans"]:
                        text_segment = s["text"]
                        if s["size"] > FONT_SIZE_THRESHOLD:
                            line_clean += text_segment
                        else:
                            # Lọc rác: Bỏ qua số trang đơn lẻ nếu nó lẫn vào footnote
                            if not re.match(r"^\s*\d+\s*$", text_segment):
                                line_note += text_segment

                    if line_clean.strip():
                        clean_text += line_clean + "\n"
                    if line_note.strip():
                        footnote_text += line_note + " "  # Nối footnote thành dòng dài

        return clean_text, footnote_text.strip()

    def log_structure_hierarchy(self, matches):
        """
        In ra cấu trúc cây của văn bản luật dựa trên kết quả Regex.
        """
        print(f"\n🔍 Tìm thấy {len(matches)} điểm đánh dấu cấu trúc.")
        print("=" * 60)
        print(f"{'LOẠI':<10} | {'CHI TIẾT':<50}")
        print("=" * 60)

        count_chuong = 0
        count_muc = 0
        count_dieu = 0

        for m in matches:
            marker = m.group(1).strip()  # VD: Chương I, Mục 1, Điều 1.
            title = m.group(3).strip()  # VD: Phạm vi điều chỉnh

            if marker.startswith("Chương"):
                count_chuong += 1
                print(f"📘 {marker}: {title.upper()}")
            elif marker.startswith("Mục"):
                count_muc += 1
                print(f"  📂 {marker}: {title}")
            elif marker.startswith("Điều"):
                count_dieu += 1
                display_title = (title[:50] + "...") if len(title) > 50 else title
                print(f"    📄 {marker} {display_title}")

        print("=" * 60)
        print(
            f"📊 THỐNG KÊ: {count_chuong} Chương | {count_muc} Mục | {count_dieu} Điều"
        )
        print("=" * 60 + "\n")

    def clean_text_for_embedding(self, text):
        """
        Làm sạch text triệt để để lưu vào DB (dùng cho semantic search).
        """
        # 1. Xóa đánh dấu trang và header/footer cố định
        # Xóa dòng "--- PAGE 123 ---"
        text = re.sub(r"--- PAGE \d+ ---", "", text)
        # Xóa các số trang đơn lẻ ở đầu/cuối dòng (thường là số trang)
        text = re.sub(r"^\s*\d+\s*$", "", text, flags=re.MULTILINE)
        # Xóa số trang ở giữa dòng với format " - 123 - " hoặc " 123 "
        text = re.sub(r"\s+-\s*\d+\s+-\s*", " ", text)
        text = re.sub(r"\s+\d+\s+(?=\n|$)", " ", text)

        text = re.sub(r"CỘNG HÒA XÃ HỘI CHỦ NGHĨA VIỆT NAM", "", text)
        text = re.sub(r"Độc lập - Tự do - Hạnh phúc", "", text)

        # 4. Nối dòng (Text Reconstruction)
        # Thay thế xuống dòng đơn lẻ bằng khoảng trắng (để nối câu bị ngắt)
        # Giữ lại xuống dòng kép (để tách đoạn)
        text = re.sub(r"(?<!\n)\n(?!\n)", " ", text)

        # 5. Chuẩn hóa khoảng trắng (xóa tab, space thừa)
        text = re.sub(r"\s+", " ", text)

        return text.strip()

    def get_coordinates_fuzzy(self, search_text, show_progress=False):
        """
        Tìm tọa độ text trong PDF gốc bằng Fuzzy Search.
        Chiến lược: Chỉ tìm kiếm một đoạn ngắn đặc trưng (Signature Phrase) ở đầu chunk.
        """
        if not search_text:
            return [], []

        # Lấy 60 ký tự đầu tiên của nội dung thực (Bỏ qua phần Tiêu đề Điều/Khoản đã được nối vào)
        # Vì Tiêu đề Điều lặp lại ở mọi chunk con, tìm theo tiêu đề sẽ ra sai vị trí.

        # Làm sạch sơ bộ search_text để tăng khả năng match (chỉ bỏ xuống dòng thừa)
        clean_search_key = re.sub(r"\s+", " ", search_text).strip()
        search_phrase = clean_search_key[:50]  # Lấy 50 ký tự đầu làm key

        locations = []
        pages_found = set()

        total_pages = len(self.doc)
        # Quét toàn bộ document (Có thể tối ưu bằng cách giới hạn range nếu biết trước)
        for i, page in enumerate(self.doc):
            # Log progress for long searches (every 100 pages)
            if show_progress and i > 0 and i % 100 == 0:
                print(f"      🔎 Tìm tọa độ... {i}/{total_pages} trang")

            # search_for trả về list các Rect (x0, y0, x1, y1)
            quads = page.search_for(search_phrase)

            if quads:
                pages_found.add(i + 1)
                for q in quads:
                    locations.append(
                        {
                            "page": i + 1,
                            # Làm tròn 2 số lẻ để giảm dung lượng JSON output
                            "rect": [
                                round(q.x0, 2),
                                round(q.y0, 2),
                                round(q.x1, 2),
                                round(q.y1, 2),
                            ],
                        }
                    )
                # Nếu tìm thấy rồi thì break để tiết kiệm thời gian (Giả định text là unique trong ngữ cảnh cục bộ)
                # break

        return list(pages_found), locations

    # --- Hàm helper để lấy footnote từ danh sách trang ---
    def _lookup_footnotes(self, page_numbers):
        """
        Input: List các số trang [1, 2]
        Output: String gộp footnote (VD: "[Trang 1]: Note...\n[Trang 2]: Note...")
        """
        collected_notes = []
        for p in page_numbers:
            if p in self.page_footnotes_map:
                note_content = self.page_footnotes_map[p]
                if note_content:
                    collected_notes.append(f"[Trang {p}]: {note_content}")

        return "\n".join(collected_notes) if collected_notes else ""

    def recursive_split(self, article_dict):
        """
        Chiến lược: Recursive Stemming + Adaptive Chunking
        Input: Article Object (Title, Content)
        Output: List of Chunks
        """
        full_text = article_dict["content"]
        article_title = article_dict["title"]  # VD: "Điều 79. Thu hồi đất..."
        article_id = article_dict["id"]

        # Regex tìm khoản: "1. ", "2. " ở đầu dòng hoặc sau dấu xuống dòng
        clause_pattern = r"(?m)(^|\n)(\d+)\.\s"
        matches = list(re.finditer(clause_pattern, full_text))

        # --- LOGIC 1: ĐIỀU KIỆN CẮT (ADAPTIVE) ---
        # Cắt nếu: Dài > 1500 ký tự HOẶC có > 5 khoản (giảm ngưỡng xuống 5 để an toàn hơn)
        should_split = len(full_text) > 1500 or len(matches) > 5

        if not should_split:
            # Case A: Giữ nguyên (Full Article Chunk)

            # 1. Tạo text sạch để lưu DB
            final_db_text = self.clean_text_for_embedding(
                f"{article_title} | {full_text}"
            )

            # 2. Tìm tọa độ (Dùng text gốc chưa clean quá nhiều để dễ match)
            # Lấy 100 ký tự đầu của nội dung Điều làm key tìm kiếm
            search_key = full_text[:100]
            pgs, coords = self.get_coordinates_fuzzy(search_key)
            footnotes_str = self._lookup_footnotes(pgs)  # Tra cứu footnote

            chunk_id = f"law_{self.law_id}_art_{article_id}"
            return [
                Document(
                    page_content=final_db_text,
                    metadata={
                        **article_dict["metadata"],
                        "chunk_id": chunk_id,
                        "chunk_type": "full_article",
                        "clause_id": None,
                        "point_id": None,
                        "page_number": pgs,
                        "coordinates": coords,
                        "chunk_footnotes": footnotes_str,
                    },
                )
            ]

        # Case B: Cắt nhỏ (Recursive Logic)
        results = []

        # 1. Tách Preamble (Lời dẫn) cấp Điều
        if matches:
            first_match_start = matches[0].start()
            article_preamble = full_text[:first_match_start].strip()
        else:
            article_preamble = ""

        # Duyệt qua từng khoản
        for i, match in enumerate(matches):
            clause_id = match.group(2)
            start = match.end()
            # Điểm cuối là điểm đầu của khoản tiếp theo, hoặc hết văn bản
            end = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
            clause_content = full_text[start:end].strip()

            # --- LOGIC 2: XỬ LÝ ĐIỂM (ADAPTIVE SUB-SPLITTING) ---
            # Thêm 'đ' vào regex cho tiếng Việt
            point_pattern = r"(?m)(^|\n|\s)([a-zđ])\)\s"
            point_matches = list(re.finditer(point_pattern, clause_content))

            # Điều kiện tách điểm: Có điểm VÀ (Nhiều điểm > 5 HOẶC Nội dung quá dài > 800)
            has_points = len(point_matches) > 0
            should_split_points = has_points and (
                len(point_matches) > 5 or len(clause_content) > 800
            )

            if not should_split_points:
                # TRƯỜNG HỢP GỘP (MERGE): Tạo Chunk cấp Khoản

                # Prepend context: Tiêu đề + Lời dẫn Điều
                # Lưu ý: article_preamble cần được clean nhẹ để nối chuỗi đẹp hơn
                clean_art_preamble = self.clean_text_for_embedding(article_preamble)

                full_chunk_text = f"{article_title} | {clean_art_preamble} | Khoản {clause_id}: {clause_content}"
                final_db_text = self.clean_text_for_embedding(full_chunk_text)

                # Tìm tọa độ: Dùng nội dung gốc của khoản để tìm
                pgs, coords = self.get_coordinates_fuzzy(clause_content[:100])
                footnotes_str = self._lookup_footnotes(pgs)

                chunk_id = f"law_{self.law_id}_art_{article_id}_clause_{clause_id}"
                results.append(
                    Document(
                        page_content=final_db_text,
                        metadata={
                            **article_dict["metadata"],
                            "chunk_id": chunk_id,
                            "chunk_type": "clause",
                            "clause_id": clause_id,
                            "point_id": None,
                            "page_number": pgs,
                            "coordinates": coords,
                            "has_points": has_points,  # Flag đánh dấu
                            "chunk_footnotes": footnotes_str,
                        },
                    )
                )
            else:
                # TRƯỜNG HỢP TÁCH (SPLIT): Cắt sâu xuống cấp Điểm

                # Tách Preamble cấp Khoản
                clause_preamble = clause_content[: point_matches[0].start()].strip()
                clean_clause_preamble = self.clean_text_for_embedding(clause_preamble)
                clean_art_preamble = self.clean_text_for_embedding(article_preamble)

                for j, p_match in enumerate(point_matches):
                    point_id = p_match.group(2)
                    p_start = p_match.end()
                    p_end = (
                        point_matches[j + 1].start()
                        if j + 1 < len(point_matches)
                        else len(clause_content)
                    )
                    point_content = clause_content[p_start:p_end].strip()

                    # Tạo Chunk Điểm (Full Context)
                    # Prepend context: Tiêu đề + Lời dẫn Điều + Khoản số + Lời dẫn Khoản
                    full_chunk_text = f"{article_title} | {clean_art_preamble} | Khoản {clause_id}: {clean_clause_preamble} | Điểm {point_id}) {point_content}"
                    final_db_text = self.clean_text_for_embedding(full_chunk_text)

                    # Tìm tọa độ điểm
                    pgs, coords = self.get_coordinates_fuzzy(point_content[:100])
                    footnotes_str = self._lookup_footnotes(pgs)

                    chunk_id = f"law_{self.law_id}_art_{article_id}_clause_{clause_id}_point_{point_id}"
                    results.append(
                        Document(
                            page_content=final_db_text,
                            metadata={
                                **article_dict["metadata"],
                                "chunk_id": chunk_id,
                                "chunk_type": "point",
                                "clause_id": clause_id,
                                "point_id": point_id,
                                "page_number": pgs,
                                "coordinates": coords,
                                "chunk_footnotes": footnotes_str,
                            },
                        )
                    )

        return results

    def process(self):
        print(f"🚀 Bắt đầu xử lý file: {self.pdf_path}")

        full_text = ""
        print(f"📄 Đang đọc PDF: Tách nội dung chính và Footnote...")

        # 1. Duyệt qua từng trang để tách Content và Footnote ngay từ đầu
        for i, page in enumerate(self.doc):
            page_num = i + 1
            clean, note = self.get_page_content_and_footnotes(page)

            full_text += clean + "\n"

            # Lưu footnote vào map nếu có
            if note:
                self.page_footnotes_map[page_num] = note

        print(f"✓ Đã đọc xong {len(self.doc)} trang. Đã lưu index Footnote.")

        # 2. Pattern bắt các tiêu đề cấu trúc (Hierarchy)
        # Regex này tìm dòng bắt đầu bằng Chương, Mục hoặc Điều
        hierarchy_pattern = (
            r"(?m)^(Chương\s+[IVXLCDM]+|Mục\s+\d+|Điều\s+(\d+)\.)\s+(.*)"
        )

        matches = list(re.finditer(hierarchy_pattern, full_text))
        self.log_structure_hierarchy(matches)
        print(f"⏳ Bắt đầu xử lý chi tiết...\n")

        for i, match in enumerate(matches):
            marker_type = match.group(1)  # Chương I, Mục 1, Điều 1.
            content_title = match.group(3).strip()

            # Progress indicator every 10 items or for articles
            if i % 10 == 0 or marker_type.startswith("Điều"):
                progress_pct = (i / len(matches)) * 100
                print(
                    f"📍 [{i+1}/{len(matches)} - {progress_pct:.1f}%] {marker_type} - {content_title[:60]}..."
                )

            start_idx = match.end()
            # Nội dung kết thúc tại điểm bắt đầu của match tiếp theo, hoặc hết văn bản
            end_idx = matches[i + 1].start() if i + 1 < len(matches) else len(full_text)
            content_body = full_text[start_idx:end_idx].strip()

            # --- CẬP NHẬT TRẠNG THÁI (State Machine) ---
            if marker_type.startswith("Chương"):
                parts = marker_type.split()
                c_id = parts[1] if len(parts) > 1 else "Unknown"
                self.current_chapter = {"id": c_id, "title": content_title}
                self.current_section = {
                    "id": None,
                    "title": None,
                }  # RESET SECTION QUAN TRỌNG

            elif marker_type.startswith("Mục"):
                parts = marker_type.split()
                s_id = parts[1] if len(parts) > 1 else "Unknown"
                self.current_section = {"id": s_id, "title": content_title}

            elif marker_type.startswith("Điều"):
                art_id = match.group(2)  # Capture số điều (group 2 trong regex)
                full_art_title = f"{marker_type} {content_title}"

                # Metadata cho Điều
                meta = {
                    "law_id": self.law_id,
                    "chapter_id": self.current_chapter["id"],
                    "chapter_title": self.current_chapter["title"],
                    "section_id": self.current_section["id"],
                    "section_title": self.current_section["title"],
                    "article_id": art_id,
                    "article_title": full_art_title,
                    "topic": "legal_document",  # Placeholder
                    "source_file": self.pdf_path.split("/")[-1],
                    "footnotes": "",  # Placeholder cho tương lai
                }

                # Gọi hàm cắt
                chunks = self.recursive_split(
                    {
                        "id": art_id,
                        "title": full_art_title,
                        "content": content_body,
                        "metadata": meta,
                    }
                )
                self.chunks.extend(chunks)
                print(
                    f"   ✓ Điều {art_id}: {len(chunks)} chunks | Tổng: {len(self.chunks)}"
                )

            # Checkpoint every 50 items
            if i > 0 and (i + 1) % 50 == 0:
                print(
                    f"\n🎯 Checkpoint: {i+1}/{len(matches)} ({(i+1)/len(matches)*100:.1f}%) - {len(self.chunks)} chunks tổng\n"
                )

        print(f"\n✅ Hoàn thành! Tổng cộng {len(self.chunks)} chunks được tạo ra.")
        return self.chunks


# ==========================================
# TEST RUNNER (Để bạn chạy thử)
# ==========================================
if __name__ == "__main__":
    # Thay tên file PDF của bạn vào đây
    PDF_FILE = "133-vbhn-vpqh.pdf"

    try:
        parser = LandLawChunkerFinal(PDF_FILE)
        final_data = parser.process()

        # Xuất kết quả
        OUTPUT_FILE = "land_law_chunks_final.json"
        # Convert Document objects to dictionaries for JSON serialization
        docs_data = [
            {
                "page_content": doc.page_content,
                "metadata": doc.metadata,
            }
            for doc in final_data
        ]
        with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
            json.dump(docs_data, f, ensure_ascii=False, indent=2)

        print(f"💾 Dữ liệu đã được lưu vào: {OUTPUT_FILE}")

    except Exception as e:
        print(f"❌ Lỗi: {e}")

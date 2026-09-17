import os
from pypdf import PdfReader, PdfWriter
from PIL import Image
from pptx import Presentation
from reportlab.lib.pagesizes import letter
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Image as RLImage
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors

class PDFToolkit:
    @staticmethod
    def merge_pdfs(pdf_list, output_path):
        """একাধিক PDF একসাথে জোড়া লাগানোর জন্য (Merge)"""
        writer = PdfWriter()
        for pdf in pdf_list:
            writer.append(pdf)
        with open(output_path, "wb") as f:
            writer.write(f)
        print(f"✓ Successfully merged into {output_path}")

    @staticmethod
    def split_pdf(input_path, output_dir):
        """একটি PDF এর প্রতিটি পেজ আলাদা করে ফেলার জন্য (Split)"""
        if not os.path.exists(output_dir):
            os.makedirs(output_dir)
            
        reader = PdfReader(input_path)
        for i, page in enumerate(reader.pages):
            writer = PdfWriter()
            writer.add_page(page)
            output_path = os.path.join(output_dir, f"page_{i+1}.pdf")
            with open(output_path, "wb") as f:
                writer.write(f)
        print(f"✓ Split complete. Pages saved in '{output_dir}'")

    @staticmethod
    def reorder_pages(input_path, output_path, page_order):
        """PDF এর পেজ নিজের ইচ্ছামত সাজানোর জন্য (Reorder/Reorganize)"""
        reader = PdfReader(input_path)
        writer = PdfWriter()
        
        for page_num in page_order:
            if page_num < len(reader.pages):
                writer.add_page(reader.pages[page_num])
                
        with open(output_path, "wb") as f:
            writer.write(f)
        print(f"✓ PDF successfully reordered and saved to {output_path}")

    @staticmethod
    def images_to_pdf(image_list, output_path):
        """একাধিক ইমেজ (JPG/PNG) থেকে একটি PDF বানানোর জন্য"""
        images = [Image.open(img).convert("RGB") for img in image_list]
        if images:
            images[0].save(output_path, save_all=True, append_images=images[1:])
            print(f"✓ Images successfully converted to {output_path}")
        else:
            print("✗ No images provided.")

    @staticmethod
    def pptx_to_pdf_pure_python(pptx_path, output_pdf_path):
        """
        কোনো Office/LibreOffice ছাড়াই সম্পূর্ণ পাইথন দিয়ে PPTX এর 
        টেক্সট এবং ইমেজ এক্সট্রাক্ট করে PDF তৈরি করার মেকানিজম।
        """
        if not os.path.exists(pptx_path):
            print(f"✗ Error: Input PPTX file not found at {pptx_path}")
            return

        try:
            prs = Presentation(pptx_path)
            doc = SimpleDocTemplate(
                output_pdf_path, 
                pagesize=letter,
                rightMargin=40, leftMargin=40, topMargin=40, bottomMargin=40
            )
            
            story = []
            styles = getSampleStyleSheet()
            
            # কাস্টম ফন্ট স্টাইল নির্ধারণ
            title_style = ParagraphStyle(
                'PPTXTitle', parent=styles['Heading1'], 
                fontSize=20, leading=24, spaceAfter=15, textColor=colors.HexColor("#1A365D")
            )
            body_style = ParagraphStyle(
                'PPTXBody', parent=styles['Normal'], 
                fontSize=12, leading=18, spaceAfter=8, textColor=colors.HexColor("#333333")
            )

            # সাময়িক ইমেজ রাখার ফোল্ডার
            temp_img_dir = "temp_pptx_images"
            if not os.path.exists(temp_img_dir):
                os.makedirs(temp_img_dir)

            print("Processing presentation slides...")
            for slide_num, slide in enumerate(prs.slides, start=1):
                story.append(Paragraph(f"--- Slide {slide_num} ---", title_style))
                
                # স্লাইডের সব শেপ (Text/Images) চেক করা
                for shape in slide.shapes:
                    # ১. টেক্সট থাকলে তা রিড করা
                    if shape.has_text_frame:
                        for paragraph in shape.text_frame.paragraphs:
                            if paragraph.text.strip():
                                story.append(Paragraph(paragraph.text, body_style))
                    
                    # ২. ইমেজ থাকলে তা এক্সট্রাক্ট করে PDF এ অ্যাড করা
                    elif shape.shape_type == 13: # 13 মানে PICTURE
                        image = shape.image
                        image_bytes = image.blob
                        temp_img_path = os.path.join(temp_img_dir, f"slide_{slide_num}_{image.filename}")
                        
                        with open(temp_img_path, "wb") as img_f:
                            img_f.write(image_bytes)
                        
                        # ReportLab-এ ইমেজ ফিট করা (প্রস্থ সর্বোচ্চ ৪৫০ পিক্সেল করা হলো)
                        story.append(Spacer(1, 5))
                        story.append(RLImage(temp_img_path, width=450, height=250))
                        story.append(Spacer(1, 5))

                # প্রতি স্লাইডের পর কিছু ফাকা জায়গা রাখা
                story.append(Spacer(1, 25))
            
            # PDF বিল্ড করা
            doc.build(story)
            print(f"✓ Pure Python Conversion Complete: {output_pdf_path}")
            
            # টেম্পোরারি ইমেজগুলো ডিলিট করে ক্লিনআপ করা
            for file in os.listdir(temp_img_dir):
                os.remove(os.path.join(temp_img_dir, file))
            os.rmdir(temp_img_dir)

        except Exception as e:
            print(f"✗ Pure Python Conversion failed: {e}")

# --- ব্যবহার করার উদাহরণ (How to use) ---
if __name__ == "__main__":
    # ১. মার্জ করার উদাহরণ
    # PDFToolkit.merge_pdfs(["file1.pdf", "file2.pdf"], "merged_output.pdf")
    
    # ২. স্প্লিট করার উদাহরণ
    # PDFToolkit.split_pdf("large_file.pdf", "./extracted_pages")
    
    # ৩. পেজ রি-অর্ডার করার উদাহরণ
    # PDFToolkit.reorder_pages("input.pdf", "reordered.pdf", [1, 2])
    
    # ৪. ইমেজ থেকে PDF
    # PDFToolkit.images_to_pdf(["img1.jpg", "img2.png"], "images_combined.pdf")
    
    # ৫. পাওয়ারপয়েন্ট ছাড়া PPTX থেকে PDF জেনারেট
    PDFToolkit.pptx_to_pdf_pure_python("Lab_1. Inroduction to Assembly Language Programming.pptx", "Lab_1. Inroduction to Assembly Language Programming.pdf")
    
    print("PDF Toolkit Ready! Choose your function inside '__main__'.")
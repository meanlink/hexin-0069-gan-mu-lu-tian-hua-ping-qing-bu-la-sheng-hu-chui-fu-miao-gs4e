from domain.training import examples


def seed(conn):
    conn.execute(
        """INSERT INTO painted_spans (code,setting,fabric_g,flat_limit_mm)
           VALUES ('SPAN-C11','Backyard scale paint model',115,24) ON CONFLICT (code) DO NOTHING""",
    )
    with conn.cursor() as cursor:
        cursor.executemany(
            """INSERT INTO sag_examples(ref,span_cm,fabric_g,droop_mm) VALUES (%s,%s,%s,%s)
               ON CONFLICT (ref) DO NOTHING""", list(examples()),
        )

    # 两跨画屏共用中扣示范排：外扣 10 / 240 cm，当前中扣 150 cm。
    # 左跨杆距 140 cm 的同一次拟合预测约 24.83 mm，高于 24 mm 平整门槛；
    # 右跨杆距 90 cm 约 8.61 mm。联合搜索可把中扣收到 140 cm（两跨均达标）。
    conn.execute(
        """INSERT INTO painted_spans (code,setting,fabric_g,flat_limit_mm)
           VALUES ('SPAN-C21L','Shared middle - left painted span',115,24),
                  ('SPAN-C21R','Shared middle - right painted span',115,24)
           ON CONFLICT (code) DO NOTHING""",
    )
    conn.execute(
        """INSERT INTO screen_pairs
           (code,title,left_span_code,right_span_code,outer_left_cm,outer_right_cm,middle_cm,created_by)
           VALUES ('PAIR-C21','Twin screens sharing one middle buckle',
                   'SPAN-C21L','SPAN-C21R',10,240,150,'operator')
           ON CONFLICT (code) DO NOTHING""",
    )
    for span_code, left_cm, right_cm in (
        ("SPAN-C21L", 10, 150),
        ("SPAN-C21R", 150, 240),
    ):
        if conn.execute(
            "SELECT 1 FROM peg_layouts WHERE span_code=%s LIMIT 1", (span_code,),
        ).fetchone() is None:
            conn.execute(
                """INSERT INTO peg_layouts (span_code,revision,left_cm,right_cm,set_by)
                   VALUES (%s,1,%s,%s,'operator')""",
                (span_code, left_cm, right_cm),
            )

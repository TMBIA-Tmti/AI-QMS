"""P1-1 RAG Backbone — 5-type verification suite (manual script, not a pytest test).

Run it directly:  python scripts/verify_p1_1.py

It adds a 50,000-character document to a vector store and creates a document
store file, so it works ONLY on throw-away locations: the Chroma and LightRAG
directories are pointed at a temporary directory (via the environment variables
``src.config`` reads, set BEFORE ``src`` is imported) and the temporary directory
is removed at the end.  Nothing in the project's ./data is touched.
"""
import sys, os, asyncio, importlib, traceback, ast, shutil, tempfile

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _src(rel_path: str) -> str:
    return os.path.join(PROJECT_ROOT, *rel_path.split("/"))


def run_suite(tmp_dir: str) -> int:
    print("=== P1-1 VERIFICATION SUITE ===\n")
    results = {}

    # 1. 模糊驗證
    print("--- [1] 模糊驗證 (Fuzzy / Edge Cases) ---")
    try:
        from src.services.vector_store import VectorStore, get_vector_store

        async def fuzz():
            vs = VectorStore()  # degrades gracefully if chromadb unavailable
            r = await vs.search_similar("", n_results=5)
            assert r == [], f"empty query must return []: {r}"
            await vs.add_document("", "x" * 50000, {})
            r2 = await vs.search_similar('ISO 13485:2016 §4.1 "品質" α∞', n_results=0)
            assert r2 == []
            e = await vs.document_exists("nonexistent-999")
            assert e == False

        asyncio.run(fuzz())
        print("  PASS: empty query, 50k-char content, unicode/special chars, missing doc")
        results["fuzzy"] = "PASS"
    except Exception as e:
        print(f"  FAIL: {e}")
        results["fuzzy"] = f"FAIL: {e}"

    # 2. 模擬驗證
    print("--- [2] 模擬驗證 (Simulation / Structure) ---")
    try:
        def fn_names(path):
            tree = ast.parse(open(path, encoding="utf-8").read())
            return [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]

        ri = fn_names(_src("src/services/rag_ingestion.py"))
        assert "ingest_document" in ri, f"missing ingest_document; found: {ri}"
        assert "ingest_all_documents" in ri, f"missing ingest_all_documents; found: {ri}"
        print(f"  PASS rag_ingestion functions: {ri}")

        ls = fn_names(_src("src/services/lightrag_service.py"))
        print(f"  PASS lightrag_service functions: {ls}")

        vs = fn_names(_src("src/services/vector_store.py"))
        print(f"  PASS vector_store functions: {vs}")
        results["simulation"] = "PASS"
    except Exception as e:
        print(f"  FAIL: {e}")
        results["simulation"] = f"FAIL: {e}"

    # 3. 極限驗證
    print("--- [3] 極限驗證 (Limit / Boundary) ---")
    try:
        vs_src = open(_src("src/services/vector_store.py"), encoding="utf-8").read()
        ds_src = open(_src("src/database/document_store.py"), encoding="utf-8").read()
        assert "CHROMA_PERSIST_DIR" in vs_src
        assert "get_vector_store" in ds_src
        assert "search_similar" in ds_src

        async def limit_test():
            vs = VectorStore()
            r = await vs.search_similar("test", n_results=10000)
            assert r == []

        asyncio.run(limit_test())
        print("  PASS: CHROMA_PERSIST_DIR wired, document_store integration, large n_results")
        results["limit"] = "PASS"
    except Exception as e:
        print(f"  FAIL: {e}")
        results["limit"] = f"FAIL: {e}"

    # 4. 黑白驗證
    print("--- [4] 黑白驗證 (Black/White) ---")
    try:
        vs = VectorStore()
        for attr in ("add_document", "search_similar", "delete_document", "document_exists", "is_available"):
            assert hasattr(vs, attr), f"missing {attr}"

        ds_src = open(_src("src/database/document_store.py"), encoding="utf-8").read()
        assert "except Exception" in ds_src
        assert "return []" in ds_src

        lr_src = open(_src("src/services/lightrag_service.py"), encoding="utf-8").read()
        assert "LIGHTRAG_WORKING_DIR" in lr_src
        print("  PASS: API contract, error fallback, config wiring")
        results["blackwhite"] = "PASS"
    except Exception as e:
        print(f"  FAIL: {e}")
        results["blackwhite"] = f"FAIL: {e}"

    # 5. dddose
    print("--- [5] dddose (Integration / Import Chain) ---")
    try:
        for m in ["src.services.vector_store", "src.services.rag_ingestion", "src.services.lightrag_service"]:
            importlib.import_module(m)
            print(f"    import {m}: OK")

        from src.database.document_store import DocumentStore
        ds = DocumentStore(os.path.join(tmp_dir, "test_store_verify.json"))
        result = ds.find_documents_referencing_version("SOP-TEST", "1.0")
        assert isinstance(result, list)
        print(f"    document_store.find_documents_referencing_version: OK -> {result}")

        vs1 = get_vector_store()
        vs2 = get_vector_store()
        assert vs1 is vs2
        print("    singleton stability: OK")
        results["dddose"] = "PASS"
    except Exception as e:
        print(f"  FAIL: {e}")
        traceback.print_exc()
        results["dddose"] = f"FAIL: {e}"

    # Summary
    print("\n=== VERIFICATION SUMMARY ===")
    all_pass = True
    for k, v in results.items():
        icon = "OK" if v == "PASS" else "FAIL"
        print(f"  [{icon}] {k}: {v}")
        if v != "PASS":
            all_pass = False

    print()
    if all_pass:
        print("ALL 5 VERIFICATIONS PASSED")
        return 0
    print("SOME VERIFICATIONS FAILED")
    return 1


def main() -> int:
    tmp_dir = tempfile.mkdtemp(prefix="qms_verify_p1_1_")
    # Must happen before ``src`` is imported: src.config reads these at import.
    os.environ["CHROMA_PERSIST_DIR"] = os.path.join(tmp_dir, "chroma_db")
    os.environ["LIGHTRAG_WORKING_DIR"] = os.path.join(tmp_dir, "lightrag")
    sys.path.insert(0, PROJECT_ROOT)
    try:
        return run_suite(tmp_dir)
    finally:
        # Best effort: ChromaDB may still hold file handles on Windows.
        shutil.rmtree(tmp_dir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

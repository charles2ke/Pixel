import io

from PIL import Image, ImageCms

from pixel import images


def test_render_replaces_embedded_profile() -> None:
    source_profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    private_marker = b"private camera identification"
    source = io.BytesIO()
    Image.new("RGB", (10, 10), (120, 60, 30)).save(
        source, "JPEG", icc_profile=source_profile + private_marker
    )

    rendered = images.render(source.getvalue())

    assert rendered is not None
    with Image.open(io.BytesIO(rendered)) as image:
        assert image.info["icc_profile"] == images._SRGB_BYTES
        assert private_marker not in image.info["icc_profile"]
        assert all(abs(a - b) < 5 for a, b in zip(image.getpixel((5, 5)), (120, 60, 30), strict=True))


def test_render_rejects_invalid_embedded_profile() -> None:
    source = io.BytesIO()
    Image.new("RGB", (10, 10)).save(source, "JPEG", icc_profile=b"invalid private profile")

    assert images.render(source.getvalue()) is None


def test_render_preserves_transparency_with_a_profile() -> None:
    profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
    source = io.BytesIO()
    Image.new("RGBA", (10, 10), (0, 0, 0, 0)).save(source, "PNG", icc_profile=profile)

    rendered = images.render(source.getvalue())

    assert rendered is not None
    with Image.open(io.BytesIO(rendered)) as image:
        assert image.getpixel((5, 5)) == (255, 255, 255)

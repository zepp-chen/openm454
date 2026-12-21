"""VDDF digital trigger on D2 with A2 dedicated to VDDRF."""
from . import vddc
from .vddf_single import VddfD2Single


def main():
    vddc.main(VddfD2Single)


if __name__ == '__main__':
    main()

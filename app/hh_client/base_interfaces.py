from abc import ABC, abstractmethod


class IVacancyRepository(ABC):
    @abstractmethod
    async def save_if_not_exists(self, vacancy: dict, commit: bool = True) -> bool:
        pass
